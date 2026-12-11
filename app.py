import argparse
import math
import os
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_file
import webview

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

app = Flask(__name__, static_folder=None)

INFILL_MAP = {
    "gyroid": "gyroid",
    "grid": "grid",
    "rectilinear": "rectilinear",
    "lines": "rectilinear",
    "honeycomb": "honeycomb",
    "triangles": "triangles",
    "cubic": "cubic",
    "concentric": "concentric",
}

SUPPORT_MAP = {
    "grid": "grid",
    "normal": "grid",
    "snug": "snug",
    "organic": "organic",
    "tree": "organic",
}


def env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def crosslink_defaults() -> dict:
    return {
        "energy_cost_kwh": env_float("DEFAULT_ENERGY_COST_KWH", 0.86),
        "labor_cost_h": env_float("DEFAULT_LABOR_COST_H", 30.0),
        "failure_rate_pct": env_float("DEFAULT_FAILURE_RATE_PCT", 10.0),
        "markup_pct": env_float("DEFAULT_MARKUP_PCT", 33.0),
        "printer_price": env_float("DEFAULT_PRINTER_PRICE", 3500.0),
        "depreciation_time_h": env_float("DEFAULT_PRINTER_DEPRECIATION_H", 2000.0),
        "service_costs_per_life": env_float("DEFAULT_PRINTER_SERVICE_COST", 300.0),
        "energy_consumption_kwh_h": env_float("DEFAULT_PRINTER_KWH_H", 0.35),
        "model_prep_min": 0.0,
        "slicing_min": 5.0,
        "material_change_min": 5.0,
        "transfer_start_min": 2.0,
        "job_removal_min": 3.0,
        "support_removal_min": 2.0,
        "additional_work_min": 2.0,
        "consumables": 1.0,
        "design_external": 0.0,
        "shipping": 0.0,
    }


@contextmanager
def get_db():
    conn = psycopg2.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("DB_NAME", "slicer_db"),
        user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD", ""),
        connect_timeout=5,
    )
    try:
        search_path = os.getenv("DB_SCHEMA", "public").strip() or "public"
        schemas = [s.strip() for s in search_path.split(",") if s.strip()]
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("SET search_path TO {}").format(
                    sql.SQL(", ").join(sql.Identifier(s) for s in schemas)
                )
            )
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def storage_dirs() -> tuple[Path, Path]:
    base = (BASE_DIR / os.getenv("STORAGE_DIR", "storage")).resolve()
    up = base / "uploads"
    gc = base / "gcode"
    up.mkdir(parents=True, exist_ok=True)
    gc.mkdir(parents=True, exist_ok=True)
    return up, gc


def resolve_prusaslicer() -> Path | None:
    cfg = os.getenv("PRUSA_SLICER_PATH", "").strip()
    candidates: list[Path] = []
    if cfg:
        cfg_path = Path(cfg)
        candidates.append(cfg_path if cfg_path.is_absolute() else (BASE_DIR / cfg_path))
    bin_dir = BASE_DIR / "bin"
    if bin_dir.is_dir():
        candidates.extend(sorted(bin_dir.rglob("prusa-slicer-console.exe")))
        candidates.extend(sorted(bin_dir.rglob("prusa-slicer.exe")))
    candidates += [
        Path(r"C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer-console.exe"),
        Path(r"C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe"),
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def parse_stl(file_path: Path) -> dict:
    data = file_path.read_bytes()
    if len(data) >= 84:
        tri_count = struct.unpack("<I", data[80:84])[0]
        if 84 + tri_count * 50 == len(data) and tri_count > 0:
            return _parse_stl_binary(data, tri_count)

    text = data.decode("utf-8", errors="ignore")
    if "facet normal" in text[:4096]:
        return _parse_stl_ascii(text)

    if len(data) >= 134:
        tri_count = min(struct.unpack("<I", data[80:84])[0], (len(data) - 84) // 50)
        if tri_count > 0:
            return _parse_stl_binary(data, tri_count)
    raise ValueError("Arquivo STL inválido.")


def _parse_stl_binary(data: bytes, tri_count: int) -> dict:
    min_x = min_y = min_z = math.inf
    max_x = max_y = max_z = -math.inf
    vol = 0.0
    unpack = struct.Struct("<12fH").unpack_from
    off = 84
    for _ in range(tri_count):
        v = unpack(data, off)
        off += 50
        v1x, v1y, v1z, v2x, v2y, v2z, v3x, v3y, v3z = v[3:12]
        min_x, max_x = min(min_x, v1x, v2x, v3x), max(max_x, v1x, v2x, v3x)
        min_y, max_y = min(min_y, v1y, v2y, v3y), max(max_y, v1y, v2y, v3y)
        min_z, max_z = min(min_z, v1z, v2z, v3z), max(max_z, v1z, v2z, v3z)
        vol += (
            v1x * (v2y * v3z - v3y * v2z)
            - v2x * (v1y * v3z - v3y * v1z)
            + v3x * (v1y * v2z - v2y * v1z)
        ) / 6.0
    return {
        "triangles": tri_count,
        "size_x": round(max_x - min_x, 2),
        "size_y": round(max_y - min_y, 2),
        "size_z": round(max_z - min_z, 2),
        "volume_cm3": round(abs(vol) / 1000.0, 3),
    }


def _parse_stl_ascii(text: str) -> dict:
    min_x = min_y = min_z = math.inf
    max_x = max_y = max_z = -math.inf
    verts = []
    vol = 0.0
    tris = 0
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("vertex "):
            continue
        p = s.split()
        if len(p) < 4:
            continue
        x, y, z = float(p[1]), float(p[2]), float(p[3])
        min_x, max_x = min(min_x, x), max(max_x, x)
        min_y, max_y = min(min_y, y), max(max_y, y)
        min_z, max_z = min(min_z, z), max(max_z, z)
        verts.append((x, y, z))
        if len(verts) == 3:
            (v1x, v1y, v1z), (v2x, v2y, v2z), (v3x, v3y, v3z) = verts
            vol += (
                v1x * (v2y * v3z - v3y * v2z)
                - v2x * (v1y * v3z - v3y * v1z)
                + v3x * (v1y * v2z - v2y * v1z)
            ) / 6.0
            verts.clear()
            tris += 1
    if tris == 0:
        raise ValueError("Nenhum triângulo encontrado no STL.")
    return {
        "triangles": tris,
        "size_x": round(max_x - min_x, 2),
        "size_y": round(max_y - min_y, 2),
        "size_z": round(max_z - min_z, 2),
        "volume_cm3": round(abs(vol) / 1000.0, 3),
    }


def validate_limits(printer: dict, preset: dict, material: dict | None, stl_metrics: dict | None) -> dict:
    errors = []
    max_speed = float(printer["max_print_speed"])
    for key, label in [
        ("print_speed", "Velocidade de impressão"),
        ("wall_speed", "Velocidade de parede"),
        ("infill_speed", "Velocidade de preenchimento"),
        ("first_layer_speed", "Velocidade da 1ª camada"),
    ]:
        val = float(preset[key])
        if val <= 0 or val > max_speed:
            errors.append(f"{label} ({val:g} mm/s) fora do limite da impressora (0 - {max_speed:g} mm/s).")

    nozzle_d = float(printer["nozzle_diameter"])
    if float(preset["layer_height"]) <= 0 or float(preset["layer_height"]) > nozzle_d:
        errors.append(f"layer_height ({preset['layer_height']} mm) excede o bico ({nozzle_d} mm).")
    if float(preset["first_layer_height"]) <= 0 or float(preset["first_layer_height"]) > nozzle_d:
        errors.append(f"first_layer_height ({preset['first_layer_height']} mm) excede o bico ({nozzle_d} mm).")

    if material:
        if float(material["temp_rec_nozzle"]) > float(printer["max_nozzle_temp"]):
            errors.append(f"Temp. bico do material ({material['temp_rec_nozzle']}°C) excede limite ({printer['max_nozzle_temp']}°C).")
        bed_t = float(material["temp_rec_bed"])
        if bed_t > 0 and not bool(printer["has_heated_bed"]):
            errors.append("Material requer mesa aquecida, mas a impressora não possui.")
        elif bed_t > float(printer["max_bed_temp"]):
            errors.append(f"Temp. mesa do material ({bed_t}°C) excede limite ({printer['max_bed_temp']}°C).")

    if stl_metrics:
        if float(stl_metrics["size_x"]) > float(printer["bed_size_x"]):
            errors.append(f"STL largura ({stl_metrics['size_x']} mm) > bed_size_x ({printer['bed_size_x']} mm).")
        if float(stl_metrics["size_y"]) > float(printer["bed_size_y"]):
            errors.append(f"STL profundidade ({stl_metrics['size_y']} mm) > bed_size_y ({printer['bed_size_y']} mm).")
        if float(stl_metrics["size_z"]) > float(printer["max_print_height_z"]):
            errors.append(f"STL altura ({stl_metrics['size_z']} mm) > max_print_height_z ({printer['max_print_height_z']} mm).")

    return {"valid": len(errors) == 0, "errors": errors}


def build_slicer_cmd(exe: str, stl_path: Path, gcode_path: Path, printer: dict, preset: dict, material: dict) -> list[str]:
    bx, by = float(printer["bed_size_x"]), float(printer["bed_size_y"])
    cmd = [
        exe,
        "--export-gcode",
        "--output", str(gcode_path),
        "--bed-shape", f"0x0,{bx:g}x0,{bx:g}x{by:g},0x{by:g}",
        "--center", f"{bx / 2:g},{by / 2:g}",
        "--max-print-height", str(printer["max_print_height_z"]),
        "--nozzle-diameter", str(printer["nozzle_diameter"]),
        "--filament-diameter", str(printer["filament_diameter"]),
        "--retract-length", str(printer["retraction_dist"]),
        "--retract-speed", str(printer["retraction_speed"]),
        "--travel-speed", str(printer["travel_speed"]),
        "--layer-height", str(preset["layer_height"]),
        "--first-layer-height", str(preset["first_layer_height"]),
        "--perimeters", str(preset["wall_count"]),
        "--bottom-solid-layers", str(preset["bottom_layers"]),
        "--top-solid-layers", str(preset["top_layers"]),
        "--fill-density", f"{float(preset['infill_density']):g}%",
        "--fill-pattern", INFILL_MAP.get(str(preset["infill_pattern"]).lower(), "gyroid"),
        "--perimeter-speed", str(preset["wall_speed"]),
        "--infill-speed", str(preset["infill_speed"]),
        "--solid-infill-speed", str(preset["print_speed"]),
        "--first-layer-speed", str(preset["first_layer_speed"]),
        "--filament-density", str(material["densidade"]),
        "--temperature", str(int(round(float(material["temp_rec_nozzle"])))),
        "--bed-temperature", str(int(round(float(material["temp_rec_bed"])))),
    ]
    if bool(preset["support_enabled"]):
        cmd += [
            "--support-material",
            "--support-material-style", SUPPORT_MAP.get(str(preset["support_type"]).lower(), "grid"),
            "--support-material-threshold", str(int(round(float(preset["support_angle"])))),
        ]
    adh = str(preset["adhesion_type"]).lower()
    if adh == "brim":
        cmd += ["--brim-width", str(preset["brim_width"]), "--skirts", "0"]
    elif adh == "raft":
        cmd += ["--raft-layers", "2", "--skirts", "0"]
    elif adh == "skirt":
        cmd += ["--brim-width", "0", "--skirts", "1"]
    else:
        cmd += ["--brim-width", "0", "--skirts", "0"]
    cmd.append(str(stl_path))
    return cmd


def parse_gcode(gcode_path: Path, density: float, filament_d: float) -> dict:
    txt = gcode_path.read_text(encoding="utf-8", errors="ignore")
    def num(pat, source=txt):
        m = re.search(pat, source, re.I)
        return float(m.group(1)) if m else None
    def txt_m(pat):
        m = re.search(pat, txt, re.I)
        return m.group(1).strip() if m else ""

    mm = num(r";\s*filament used \[mm\]\s*=\s*([0-9.]+)") or 0.0
    cm3 = num(r";\s*filament used \[cm3\]\s*=\s*([0-9.]+)")
    if cm3 is None:
        cm3 = (mm * math.pi * (filament_d / 2) ** 2) / 1000.0
    grams = num(r";\s*(?:total\s+)?filament used \[g\]\s*=\s*([0-9.]+)")
    if grams is None:
        grams = cm3 * density

    pt = txt_m(r";\s*estimated printing time \(normal mode\)\s*=\s*(.+)") or "0m 0s"
    flt = txt_m(r";\s*estimated first layer printing time \(normal mode\)\s*=\s*(.+)")
    d = num(r"(\d+)\s*d", pt) or 0
    h = num(r"(\d+)\s*h", pt) or 0
    m = num(r"(\d+)\s*m", pt) or 0
    s = num(r"(\d+)\s*s", pt) or 0
    hours = d * 24 + h + m / 60 + s / 3600

    return {
        "print_time_str": pt,
        "first_layer_time_str": flt,
        "print_time_hours": round(hours, 4),
        "filament_mm": round(mm, 2),
        "filament_m": round(mm / 1000.0, 3),
        "filament_cm3": round(cm3, 2),
        "filament_g": round(grams, 2),
    }


def calc_crosslink(weight_g: float, print_hours: float, density: float, price_kg: float, fil_d: float, p: dict) -> dict:
    energy_kwh = float(p.get("energy_cost_kwh", 0.86))
    labor_h = float(p.get("labor_cost_h", 30.0))
    fail_pct = float(p.get("failure_rate_pct", 10.0))
    markup_pct = float(p.get("markup_pct", 33.0))
    depr_h = max(float(p.get("depreciation_time_h", 2000.0)), 1.0)
    depr_rate = (float(p.get("printer_price", 3500.0)) + float(p.get("service_costs_per_life", 300.0))) / depr_h
    kwh_h = float(p.get("energy_consumption_kwh_h", 0.35))

    prep_min = sum(float(p.get(k, 0.0)) for k in ("model_prep_min", "slicing_min", "material_change_min", "transfer_start_min"))
    post_min = sum(float(p.get(k, 0.0)) for k in ("job_removal_min", "support_removal_min", "additional_work_min"))

    filament_cost = (weight_g / 1000.0) * price_kg
    electricity_cost = print_hours * kwh_h * energy_kwh
    depreciation_cost = print_hours * depr_rate
    prep_cost = (prep_min / 60.0) * labor_h
    post_cost = (post_min / 60.0) * labor_h
    consumables = float(p.get("consumables", 1.0))
    design = float(p.get("design_external", 0.0))
    shipping = float(p.get("shipping", 0.0))

    subtotal = design + filament_cost + electricity_cost + depreciation_cost + prep_cost + post_cost + consumables
    with_failures = subtotal * (fail_pct / 100.0 + 1.0)
    suggested = with_failures * (1.0 + markup_pct / 100.0)
    total = suggested + shipping

    return {
        "filament_cost": round(filament_cost, 2),
        "electricity_cost": round(electricity_cost, 2),
        "depreciation_cost": round(depreciation_cost, 2),
        "preparation_cost": round(prep_cost, 2),
        "post_processing_cost": round(post_cost, 2),
        "consumables_cost": round(consumables, 2),
        "design_cost": round(design, 2),
        "subtotal": round(subtotal, 2),
        "including_failures": round(with_failures, 2),
        "suggested_price": round(suggested, 2),
        "shipping_cost": round(shipping, 2),
        "total_with_shipping": round(total, 2),
    }


@app.get("/")
def index():
    return send_file(BASE_DIR / "index.html")

@app.get("/src/output.css")
def style():
    return send_file(BASE_DIR / "src" / "output.css")


@app.get("/api/bootstrap")
def api_bootstrap():
    slicer_exe = resolve_prusaslicer()
    db_info = {"ok": False, "schema_ready": False, "missing_tables": [], "error": ""}
    printers, presets, materials = [], [], []
    required_tables = ("impressora", "predefinicao", "material", "pos_fatiamento")

    try:
        with get_db() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT current_database() AS db;")
                db_name = cur.fetchone()["db"]
                cur.execute(
                    """
                    SELECT table_name FROM information_schema.tables
                    WHERE table_schema = ANY(current_schemas(false))
                      AND table_name = ANY(%s);
                    """,
                    (list(required_tables),),
                )
                existing_tables = {row["table_name"] for row in cur.fetchall()}
                missing_tables = [table for table in required_tables if table not in existing_tables]
                db_info = {
                    "ok": True,
                    "database": db_name,
                    "schema_ready": not missing_tables,
                    "missing_tables": missing_tables,
                }
                if not missing_tables:
                    cur.execute("SELECT * FROM impressora ORDER BY id;")
                    printers = [dict(r) for r in cur.fetchall()]
                    cur.execute("SELECT * FROM predefinicao ORDER BY id;")
                    presets = [dict(r) for r in cur.fetchall()]
                    cur.execute("SELECT * FROM material ORDER BY id;")
                    materials = [dict(r) for r in cur.fetchall()]
    except Exception as exc:
        db_info["error"] = str(exc)

    return jsonify({
        "db": db_info,
        "slicer": {"found": slicer_exe is not None, "path": str(slicer_exe) if slicer_exe else os.getenv("PRUSA_SLICER_PATH", "")},
        "printers": printers,
        "presets": presets,
        "materials": materials,
        "crosslink_defaults": crosslink_defaults(),
    })


@app.post("/api/upload-stl")
def api_upload_stl():
    up_dir, _ = storage_dirs()
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".stl"):
        return jsonify({"error": "Envie um arquivo .stl válido."}), 400
    clean = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(f.filename).stem) or "modelo"
    file_id = f"{uuid.uuid4().hex[:8]}_{clean}.stl"
    path = up_dir / file_id
    f.save(path)
    try:
        metrics = parse_stl(path)
    except Exception as exc:
        path.unlink(missing_ok=True)
        return jsonify({"error": str(exc)}), 400
    return jsonify({"file_id": file_id, "filename": f.filename, "metrics": metrics})


@app.post("/api/validate")
def api_validate():
    data = request.get_json(silent=True) or {}
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM impressora WHERE id = %s;", (int(data["printer_id"]),))
            printer = cur.fetchone()
            mat = None
            if data.get("material_id"):
                cur.execute("SELECT * FROM material WHERE id = %s;", (int(data["material_id"]),))
                mat = cur.fetchone()
    if not printer:
        return jsonify({"valid": False, "errors": ["Impressora não encontrada."]}), 404
    return jsonify(validate_limits(dict(printer), data["preset"], dict(mat) if mat else None, data.get("stl_metrics")))


@app.post("/api/presets")
def api_create_preset():
    data = request.get_json(silent=True) or {}
    name = str(data.get("predefinicao") or "").strip()
    if not name:
        return jsonify({"error": "Informe o nome da predefinição."}), 400
    try:
        with get_db() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    INSERT INTO predefinicao (
                        predefinicao, layer_height, first_layer_height, wall_count, bottom_layers, top_layers,
                        infill_density, infill_pattern, support_enabled, support_type, support_angle,
                        print_speed, wall_speed, infill_speed, first_layer_speed, brim_width, adhesion_type
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s
                    ) RETURNING id;
                    """,
                    (
                        name,
                        float(data["layer_height"]), float(data["first_layer_height"]),
                        int(data["wall_count"]), int(data["bottom_layers"]), int(data["top_layers"]),
                        float(data["infill_density"]), str(data["infill_pattern"]),
                        bool(data["support_enabled"]), str(data["support_type"]), float(data["support_angle"]),
                        float(data["print_speed"]), float(data["wall_speed"]),
                        float(data["infill_speed"]), float(data["first_layer_speed"]),
                        float(data["brim_width"]), str(data["adhesion_type"]),
                    ),
                )
                new_id = cur.fetchone()["id"]
                cur.execute("SELECT * FROM predefinicao ORDER BY id;")
                presets = [dict(r) for r in cur.fetchall()]
        return jsonify({"ok": True, "id": new_id, "presets": presets})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/presets/<int:preset_id>")
def api_delete_preset(preset_id):
    try:
        with get_db() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "DELETE FROM predefinicao WHERE id = %s RETURNING id;",
                    (preset_id,),
                )
                if not cur.fetchone():
                    return jsonify({"error": "Predefinição não encontrada."}), 404
                cur.execute("SELECT * FROM predefinicao ORDER BY id;")
                presets = [dict(row) for row in cur.fetchall()]
        return jsonify({"ok": True, "presets": presets})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/slice")
def api_slice():
    up_dir, gc_dir = storage_dirs()
    data = request.get_json(silent=True) or {}
    file_id = Path(str(data.get("file_id", ""))).name
    stl_path = up_dir / file_id
    if not file_id or not stl_path.is_file():
        return jsonify({"error": "Carregue um arquivo .stl primeiro."}), 400

    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM impressora WHERE id = %s;", (int(data["printer_id"]),))
            printer = cur.fetchone()
            cur.execute("SELECT * FROM material WHERE id = %s;", (int(data["material_id"]),))
            material = cur.fetchone()

    if not printer or not material:
        return jsonify({"error": "Impressora ou material não encontrado."}), 404

    stl_metrics = parse_stl(stl_path)
    validation = validate_limits(dict(printer), data["preset"], dict(material), stl_metrics)
    if not validation["valid"]:
        return jsonify({"error": "Limites da impressora excedidos.", "validation": validation}), 400

    gcode_path = gc_dir / f"{stl_path.stem}.gcode"
    slicer_exe = resolve_prusaslicer()
    cmd = build_slicer_cmd(
        str(slicer_exe) if slicer_exe else "prusa-slicer-console.exe",
        stl_path, gcode_path, dict(printer), data["preset"], dict(material)
    )

    if slicer_exe is None:
        return jsonify({
            "stopped_at_slicer": True,
            "message": "PrusaSlicer não encontrado no sistema. Os dados foram validados e o comando foi montado, parando aqui.",
            "command": " ".join(cmd),
        }), 200

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    if proc.returncode != 0 or not gcode_path.is_file():
        return jsonify({"error": f"PrusaSlicer falhou: {proc.stderr or proc.stdout}"}), 500

    metrics = parse_gcode(gcode_path, float(material["densidade"]), float(printer["filament_diameter"]))
    quote = calc_crosslink(
        metrics["filament_g"], metrics["print_time_hours"],
        float(material["densidade"]), float(material["valor_rolo"]),
        float(printer["filament_diameter"]), data.get("crosslink") or crosslink_defaults()
    )

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pos_fatiamento
                    (local_arquivo, valor_rec, print_time_str, first_layer_time_str, filament_mm, filament_m, filament_cm3, filament_g)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (
                    str(gcode_path), quote["total_with_shipping"],
                    metrics["print_time_str"], metrics["first_layer_time_str"],
                    metrics["filament_mm"], metrics["filament_m"], metrics["filament_cm3"], metrics["filament_g"],
                ),
            )
            pos_fatiamento_id = cur.fetchone()[0]

    return jsonify({"pos_fatiamento_id": pos_fatiamento_id, "slicer_metrics": metrics, "quote": quote, "gcode_path": str(gcode_path)})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--web", action="store_true")
    args = parser.parse_args()

    host = os.getenv("FLASK_HOST", "127.0.0.1")
    port = int(os.getenv("FLASK_PORT", "5050"))

    if args.web:
        app.run(host=host, port=port, debug=False)
        return

    threading.Thread(
        target=lambda: app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True),
        daemon=True,
    ).start()

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.1)

    webview.create_window("Slicer 3D", f"http://{host}:{port}", width=1320, height=840, min_size=(1024, 680))
    webview.start()


if __name__ == "__main__":
    main()
