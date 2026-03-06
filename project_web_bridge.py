from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import zipfile
from collections import OrderedDict
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as EMAIL_POLICY
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
import xml.etree.ElementTree as ET


ROOT_DIR = Path(__file__).resolve().parent
HTML_PATH = ROOT_DIR / "ikea_table_config.html"
DW_PROJECT_DIR = ROOT_DIR / "dw_project"
PROJECTS_ROOT = ROOT_DIR / "demo_projects"
LOCAL_CACHE_DIR = ROOT_DIR / "tmp"
LOCAL_RESULT_HTML = LOCAL_CACHE_DIR / "latest_result_webhtml.html"

TEMPLATE_PROJECT_FILE = DW_PROJECT_DIR / "IKEA_Table_Auto.driveprojx"
TEMPLATE_GROUP_FILE = DW_PROJECT_DIR / "IKEA_Table_Auto.drivegroup"
TEMPLATE_MODEL_FILE = DW_PROJECT_DIR / "IKEA_Table_new.SLDPRT"
TEMPLATE_SWB_FILE = ROOT_DIR / "ikea_table.swb"

VM_NAME = "Windows 11"
VM_PROJECT_ROOT = r"C:\DriveWorkSolo\IKEA_Table"
VM_PROJECT_FILE = rf"{VM_PROJECT_ROOT}\IKEA_Table_Auto.driveprojx"
VM_GROUP_FILE = rf"{VM_PROJECT_ROOT}\IKEA_Table_Auto.drivegroup"
VM_SWB_FILE = rf"{VM_PROJECT_ROOT}\ikea_table.swb"
VM_MODEL_FILE = rf"{VM_PROJECT_ROOT}\IKEA_Table.sldprt"
VM_RESULTS_ROOT = rf"{VM_PROJECT_ROOT}\Results"

REDIS_HOST = os.environ.get("DW_REDIS_HOST", "127.0.0.1")
REDIS_PORT = int(os.environ.get("DW_REDIS_PORT", "6379"))
REDIS_USERNAME = os.environ.get("DW_REDIS_USERNAME", "")
REDIS_PASSWORD = os.environ.get("DW_REDIS_PASSWORD", "q1w2e3r4t5")

PROJECT_INDEX_KEY = os.environ.get("DW_PROJECT_INDEX_KEY", "dw:demo:project_ids")
ACTIVE_PROJECT_KEY = os.environ.get("DW_ACTIVE_PROJECT_KEY", "dw:demo:active_project_id")
PROJECT_KEY_PREFIX = os.environ.get("DW_PROJECT_KEY_PREFIX", "dw:demo:project:")

CONTROL_ORDER = ["TableLength", "TableWidth", "TableHeight", "TopThickness"]
UI_KEY_MAP = {
    "TableLength": "length",
    "TableWidth": "width",
    "TableHeight": "height",
    "TopThickness": "topThickness",
}
CONTROL_DEFAULT_STEP = {
    "TableLength": 10,
    "TableWidth": 10,
    "TableHeight": 10,
    "TopThickness": 1,
}
TEMPLATE_DEFAULT_VALUES = OrderedDict(
    {
        "TableLength": 2200,
        "TableWidth": 1000,
        "TableHeight": 740,
        "TopThickness": 40,
    }
)
STEP_UPLOADED = "uploaded"
STEP_GENERATED = "generated"
STEP_SYNCED = "synced"
VALID_STEPS = {STEP_UPLOADED, STEP_GENERATED, STEP_SYNCED}


def local_name(tag: str) -> str:
    return tag.split("}", 1)[-1]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_after_threshold(candidate_iso: str | None, threshold_iso: str | None) -> bool:
    if not threshold_iso:
        return True
    candidate = parse_iso_datetime(candidate_iso)
    threshold = parse_iso_datetime(threshold_iso)
    if candidate is None or threshold is None:
        return True
    return candidate >= threshold


def parse_numeric(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    return int(float(text))


def decode_process_text(raw: bytes) -> str:
    for encoding in ("utf-8", "gbk", "cp936"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def prlctl_exec(*args: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["prlctl", "exec", VM_NAME, *args],
        capture_output=True,
        text=False,
        check=False,
    )
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        decode_process_text(result.stdout),
        decode_process_text(result.stderr),
    )


def local_path_to_mac_unc(local_path: Path) -> str:
    relative_path = local_path.resolve().relative_to(ROOT_DIR)
    unc = r"\\Mac\Home\driveworks"
    if relative_path.parts:
        unc += "\\" + "\\".join(relative_path.parts)
    return unc


def require_template_files() -> None:
    required = [
        TEMPLATE_PROJECT_FILE,
        TEMPLATE_GROUP_FILE,
        TEMPLATE_MODEL_FILE,
        TEMPLATE_SWB_FILE,
    ]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise RuntimeError(f"Missing template files: {', '.join(missing)}")


def sanitize_filename(filename: str) -> str:
    name = Path(filename).name.strip()
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    return safe or "original_image"


def slugify(value: str) -> str:
    lowered = value.strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    return slug or "project"


def read_project_xml_bytes(project_file: Path) -> tuple[list[zipfile.ZipInfo], dict[str, bytes]]:
    with zipfile.ZipFile(project_file, "r") as archive:
        infos = archive.infolist()
        payloads = {info.filename: archive.read(info.filename) for info in infos}
    return infos, payloads


def child_value(parent: ET.Element, child_name: str) -> str:
    for child in parent:
        if local_name(child.tag) != child_name:
            continue
        for node in child:
            if local_name(node.tag) == "Value":
                return (node.text or "").strip()
        return ""
    return ""


def set_child_value(parent: ET.Element, child_name: str, value: int) -> None:
    target = None
    for child in parent:
        if local_name(child.tag) == child_name:
            target = child
            break

    if target is None:
        namespace = ""
        if parent.tag.startswith("{"):
            namespace = parent.tag.split("}", 1)[0] + "}"
        target = ET.SubElement(parent, f"{namespace}{child_name}")

    value_node = None
    for child in target:
        if local_name(child.tag) == "Value":
            value_node = child
            break

    if value_node is None:
        namespace = ""
        if target.tag.startswith("{"):
            namespace = target.tag.split("}", 1)[0] + "}"
        value_node = ET.SubElement(target, f"{namespace}Value")

    value_node.text = str(value)


def read_project_controls(project_file: Path) -> OrderedDict[str, dict[str, Any]]:
    _, payloads = read_project_xml_bytes(project_file)
    root = ET.fromstring(payloads["driveProj/project.xml"])

    controls: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for element in root.iter():
        if local_name(element.tag) != "NumericTextBox":
            continue
        control_name = element.attrib.get("Name", "")
        if control_name not in CONTROL_ORDER:
            continue

        controls[control_name] = {
            "name": control_name,
            "uiKey": UI_KEY_MAP[control_name],
            "caption": child_value(element, "Caption"),
            "value": parse_numeric(child_value(element, "DefaultValue")),
            "sourceValue": parse_numeric(child_value(element, "Source")),
            "minimum": parse_numeric(child_value(element, "Minimum")),
            "maximum": parse_numeric(child_value(element, "Maximum")),
            "step": parse_numeric(child_value(element, "Steps"))
            or parse_numeric(child_value(element, "Increment"))
            or CONTROL_DEFAULT_STEP[control_name],
        }

    missing = [name for name in CONTROL_ORDER if name not in controls]
    if missing:
        raise RuntimeError(f"Missing controls in project.xml: {', '.join(missing)}")

    return controls


def update_project_controls(project_file: Path, new_values: dict[str, int]) -> OrderedDict[str, dict[str, Any]]:
    infos, payloads = read_project_xml_bytes(project_file)
    root = ET.fromstring(payloads["driveProj/project.xml"])

    seen = set()
    for element in root.iter():
        if local_name(element.tag) != "NumericTextBox":
            continue
        control_name = element.attrib.get("Name", "")
        if control_name not in CONTROL_ORDER:
            continue
        value = new_values[control_name]
        set_child_value(element, "DefaultValue", value)
        set_child_value(element, "Source", value)
        seen.add(control_name)

    missing = [name for name in CONTROL_ORDER if name not in seen]
    if missing:
        raise RuntimeError(f"Missing controls while updating project.xml: {', '.join(missing)}")

    payloads["driveProj/project.xml"] = ET.tostring(root, encoding="utf-8", xml_declaration=True)

    temp_fd, temp_path = tempfile.mkstemp(suffix=".driveprojx")
    os.close(temp_fd)
    Path(temp_path).unlink(missing_ok=True)

    try:
        with zipfile.ZipFile(temp_path, "w") as archive:
            for info in infos:
                new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                new_info.comment = info.comment
                new_info.extra = info.extra
                new_info.internal_attr = info.internal_attr
                new_info.external_attr = info.external_attr
                new_info.create_system = info.create_system
                new_info.compress_type = zipfile.ZIP_STORED
                archive.writestr(new_info, payloads[info.filename])
        shutil.move(temp_path, project_file)
    finally:
        Path(temp_path).unlink(missing_ok=True)

    return read_project_controls(project_file)


def validate_values(values: dict[str, Any], controls: OrderedDict[str, dict[str, Any]]) -> dict[str, int]:
    validated: dict[str, int] = {}
    for name in CONTROL_ORDER:
        raw_value = values.get(name)
        if raw_value is None:
            raise ValueError(f"Missing value: {name}")

        try:
            numeric = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid numeric value for {name}") from exc

        control = controls[name]
        minimum = control["minimum"]
        maximum = control["maximum"]
        if minimum is not None and numeric < minimum:
            raise ValueError(f"{name} is below minimum {minimum}")
        if maximum is not None and numeric > maximum:
            raise ValueError(f"{name} is above maximum {maximum}")
        validated[name] = numeric

    return validated


class RedisProtocolError(RuntimeError):
    pass


class RedisClient:
    def __init__(
        self,
        host: str,
        port: int,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 3.0,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.timeout = timeout

    def execute(self, *parts: str) -> Any:
        if self.username:
            try:
                return self._execute_once(*parts, use_username=True)
            except RedisProtocolError as exc:
                if "WRONGPASS" not in str(exc):
                    raise
        return self._execute_once(*parts, use_username=False)

    def _execute_once(self, *parts: str, use_username: bool) -> Any:
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as conn:
            conn.settimeout(self.timeout)
            reader = conn.makefile("rb")
            if self.password:
                if use_username and self.username:
                    self._write_command(conn, "AUTH", self.username, self.password)
                else:
                    self._write_command(conn, "AUTH", self.password)
                self._read_response(reader)
            self._write_command(conn, *parts)
            return self._read_response(reader)

    def _write_command(self, conn: socket.socket, *parts: str) -> None:
        payload = [f"*{len(parts)}\r\n".encode("utf-8")]
        for part in parts:
            chunk = str(part).encode("utf-8")
            payload.append(f"${len(chunk)}\r\n".encode("utf-8"))
            payload.append(chunk)
            payload.append(b"\r\n")
        conn.sendall(b"".join(payload))

    def _read_line(self, reader: Any) -> bytes:
        line = reader.readline()
        if not line:
            raise RedisProtocolError("Unexpected EOF from Redis")
        if not line.endswith(b"\r\n"):
            raise RedisProtocolError("Invalid Redis response line")
        return line[:-2]

    def _read_response(self, reader: Any) -> Any:
        prefix = reader.read(1)
        if not prefix:
            raise RedisProtocolError("Empty Redis response")
        if prefix == b"+":
            return self._read_line(reader).decode("utf-8", errors="replace")
        if prefix == b"-":
            raise RedisProtocolError(self._read_line(reader).decode("utf-8", errors="replace"))
        if prefix == b":":
            return int(self._read_line(reader))
        if prefix == b"$":
            length = int(self._read_line(reader))
            if length == -1:
                return None
            data = reader.read(length)
            reader.read(2)
            return data.decode("utf-8", errors="replace")
        if prefix == b"*":
            length = int(self._read_line(reader))
            if length == -1:
                return None
            return [self._read_response(reader) for _ in range(length)]
        raise RedisProtocolError(f"Unsupported Redis response type: {prefix!r}")


def redis_client() -> RedisClient:
    return RedisClient(
        REDIS_HOST,
        REDIS_PORT,
        username=REDIS_USERNAME,
        password=REDIS_PASSWORD,
    )


def redis_get_json(key: str, default: Any = None) -> Any:
    raw = redis_client().execute("GET", key)
    if raw in (None, ""):
        return default
    return json.loads(raw)


def redis_set_json(key: str, value: Any) -> None:
    redis_client().execute("SET", key, json.dumps(value, ensure_ascii=False))


def redis_get_string(key: str) -> str | None:
    raw = redis_client().execute("GET", key)
    if raw in (None, ""):
        return None
    return str(raw)


def redis_set_string(key: str, value: str) -> None:
    redis_client().execute("SET", key, value)


def project_key(project_id: str) -> str:
    return f"{PROJECT_KEY_PREFIX}{project_id}"


def derive_project_step(project: dict[str, Any]) -> str | None:
    status = project.get("status", {})
    if status.get("syncedToSolidWorks"):
        return STEP_SYNCED
    if status.get("artifactsGenerated"):
        return STEP_GENERATED
    if status.get("imageUploaded"):
        return STEP_UPLOADED
    return None


def normalize_project_record(project: dict[str, Any]) -> dict[str, Any]:
    status = project.setdefault("status", {})
    files = project.setdefault("files", {})

    status["imageUploaded"] = bool(status.get("imageUploaded") or files.get("originalImage"))
    status["artifactsGenerated"] = bool(
        status.get("artifactsGenerated")
        or (files.get("projectFile") and files.get("groupFile") and files.get("modelFile") and files.get("swb"))
    )
    status["syncedToSolidWorks"] = bool(status.get("syncedToSolidWorks"))

    project["step"] = derive_project_step(project)
    return project


def load_project_index() -> list[str]:
    value = redis_get_json(PROJECT_INDEX_KEY, default=[])
    return value if isinstance(value, list) else []


def save_project_index(project_ids: list[str]) -> None:
    redis_set_json(PROJECT_INDEX_KEY, project_ids)


def load_project_record(project_id: str) -> dict[str, Any] | None:
    value = redis_get_json(project_key(project_id), default=None)
    if not isinstance(value, dict):
        return None
    return normalize_project_record(value)


def save_project_record(project: dict[str, Any]) -> dict[str, Any]:
    normalize_project_record(project)
    project["updatedAt"] = now_iso()
    redis_set_json(project_key(project["id"]), project)
    return project


def set_active_project(project_id: str) -> None:
    redis_set_string(ACTIVE_PROJECT_KEY, project_id)


def clear_active_project() -> None:
    redis_client().execute("DEL", ACTIVE_PROJECT_KEY)


def get_active_project() -> dict[str, Any] | None:
    active_id = redis_get_string(ACTIVE_PROJECT_KEY)
    if not active_id:
        return None
    project = load_project_record(active_id)
    if project is not None:
        return project
    clear_active_project()
    return None


def require_active_project() -> dict[str, Any]:
    project = get_active_project()
    if project is None:
        raise ValueError("No active project. Upload a source image first.")
    return project


def upsert_project_index(project_id: str) -> None:
    current = [item for item in load_project_index() if item != project_id]
    current.insert(0, project_id)
    save_project_index(current)


def find_project_by_name(project_name: str) -> dict[str, Any] | None:
    target_name = project_name.strip().lower()
    target_slug = slugify(project_name)
    for project_id in load_project_index():
        project = load_project_record(project_id)
        if project is None:
            continue
        if project.get("slug") == target_slug:
            return project
        current_name = str(project.get("name", "")).strip().lower()
        if current_name == target_name:
            return project
    return None


def desired_project_directory(project_name: str) -> Path:
    PROJECTS_ROOT.mkdir(parents=True, exist_ok=True)
    return PROJECTS_ROOT / slugify(project_name)


def update_project_file_paths(project: dict[str, Any], old_root: Path, new_root: Path) -> None:
    files = project.get("files", {})
    for key, path_text in list(files.items()):
        if not path_text:
            continue
        path = Path(path_text)
        try:
            relative = path.relative_to(old_root)
            files[key] = str(new_root / relative)
        except ValueError:
            files[key] = str(new_root / path.name)


def migrate_project_directory_if_needed(project: dict[str, Any]) -> dict[str, Any]:
    current_dir = Path(project["directory"])
    desired_dir = desired_project_directory(project["name"])
    if current_dir == desired_dir:
        return project
    if not current_dir.exists():
        project["directory"] = str(desired_dir)
        return project
    if desired_dir.exists():
        return project

    shutil.move(str(current_dir), str(desired_dir))
    update_project_file_paths(project, current_dir, desired_dir)
    project["directory"] = str(desired_dir)
    save_project_record(project)
    return project


def summarize_file(path_text: str | None) -> dict[str, Any]:
    if not path_text:
        return {"path": "", "name": "", "exists": False}
    path = Path(path_text)
    return {
        "path": str(path),
        "name": path.name,
        "exists": path.exists(),
    }


def project_summary(project: dict[str, Any]) -> dict[str, Any]:
    files = project.get("files", {})
    return {
        "id": project["id"],
        "name": project["name"],
        "slug": project["slug"],
        "directory": project["directory"],
        "createdAt": project["createdAt"],
        "updatedAt": project["updatedAt"],
        "step": project.get("step"),
        "status": project["status"],
        "resultBaselineAt": project.get("resultBaselineAt"),
        "lastSync": project.get("lastSync"),
        "defaultValues": dict(TEMPLATE_DEFAULT_VALUES),
        "files": {
            "originalImage": summarize_file(files.get("originalImage")),
            "swb": summarize_file(files.get("swb")),
            "projectFile": summarize_file(files.get("projectFile")),
            "groupFile": summarize_file(files.get("groupFile")),
            "modelFile": summarize_file(files.get("modelFile")),
        },
    }


def build_project_state_payload() -> dict[str, Any]:
    project = get_active_project()
    if project is None:
        return {"ok": True, "project": None, "updatedAt": now_iso()}

    latest_finish = None
    latest_result_html = None
    if project["status"].get("syncedToSolidWorks"):
        latest_finish = latest_finish_summary(after_iso=project.get("resultBaselineAt"))
        latest_result_html = latest_result_html_summary(after_iso=project.get("resultBaselineAt"), refresh_copy=False)

    return {
        "ok": True,
        "project": project_summary(project),
        "latestFinish": latest_finish,
        "latestResultHtml": latest_result_html,
        "updatedAt": now_iso(),
    }


def create_project_directory(project_name: str) -> Path:
    directory = desired_project_directory(project_name)
    index = 1
    while directory.exists():
        directory = PROJECTS_ROOT / f"{slugify(project_name)}_{index:02d}"
        index += 1
    directory.mkdir(parents=True, exist_ok=False)
    return directory


def create_project_from_upload(
    project_name: str,
    filename: str,
    payload: bytes,
) -> tuple[dict[str, Any], bool]:
    clean_name = project_name.strip()
    if not clean_name:
        raise ValueError("Project name is required.")
    if not payload:
        raise ValueError("Source image is required.")

    existing_project = find_project_by_name(clean_name)
    if existing_project is not None:
        existing_project = migrate_project_directory_if_needed(existing_project)
        set_active_project(existing_project["id"])
        upsert_project_index(existing_project["id"])
        LOCAL_RESULT_HTML.unlink(missing_ok=True)
        return existing_project, False

    directory = create_project_directory(clean_name)
    image_name = sanitize_filename(filename)
    image_path = directory / image_name
    image_path.write_bytes(payload)

    project_id = directory.name
    project = {
        "id": project_id,
        "name": clean_name,
        "slug": slugify(clean_name),
        "directory": str(directory),
        "createdAt": now_iso(),
        "updatedAt": now_iso(),
        "status": {
            "imageUploaded": True,
            "artifactsGenerated": False,
            "syncedToSolidWorks": False,
        },
        "step": STEP_UPLOADED,
        "files": {
            "originalImage": str(image_path),
            "swb": None,
            "projectFile": None,
            "groupFile": None,
            "modelFile": None,
        },
        "resultBaselineAt": None,
        "lastSync": None,
    }
    save_project_record(project)
    upsert_project_index(project_id)
    set_active_project(project_id)
    LOCAL_RESULT_HTML.unlink(missing_ok=True)
    return project, True


def generate_artifacts_for_project(project: dict[str, Any]) -> dict[str, Any]:
    require_template_files()
    directory = Path(project["directory"])
    if not directory.exists():
        raise RuntimeError("Project directory does not exist.")

    swb_path = directory / TEMPLATE_SWB_FILE.name
    project_file = directory / TEMPLATE_PROJECT_FILE.name
    group_file = directory / TEMPLATE_GROUP_FILE.name
    model_file = directory / "IKEA_Table.sldprt"

    shutil.copy2(TEMPLATE_SWB_FILE, swb_path)
    shutil.copy2(TEMPLATE_PROJECT_FILE, project_file)
    shutil.copy2(TEMPLATE_GROUP_FILE, group_file)
    shutil.copy2(TEMPLATE_MODEL_FILE, model_file)
    update_project_controls(project_file, dict(TEMPLATE_DEFAULT_VALUES))

    project["files"]["swb"] = str(swb_path)
    project["files"]["projectFile"] = str(project_file)
    project["files"]["groupFile"] = str(group_file)
    project["files"]["modelFile"] = str(model_file)
    project["status"]["artifactsGenerated"] = True
    project["status"]["syncedToSolidWorks"] = False
    project["step"] = STEP_GENERATED
    project["resultBaselineAt"] = None
    project["lastSync"] = None
    save_project_record(project)
    LOCAL_RESULT_HTML.unlink(missing_ok=True)
    return project


def copy_local_file_to_vm(local_path: Path, vm_path: str) -> dict[str, Any]:
    if not local_path.exists():
        raise RuntimeError(f"Local file not found: {local_path}")

    source_unc = local_path_to_mac_unc(local_path)
    ps_script = f"""
$src = @'
{source_unc}
'@
$dst = @'
{vm_path}
'@
$dstDir = Split-Path -Parent $dst
New-Item -ItemType Directory -Path $dstDir -Force | Out-Null
Copy-Item -LiteralPath $src -Destination $dst -Force
Write-Output 'COPIED'
"""
    result = prlctl_exec("powershell", "-NoProfile", "-Command", ps_script)
    return {
        "ok": result.returncode == 0,
        "source": str(local_path),
        "destination": vm_path,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }


def sync_project_artifacts_to_vm(project: dict[str, Any]) -> dict[str, Any]:
    if not project["status"].get("artifactsGenerated"):
        raise ValueError("Generate the model and project first.")

    files = project["files"]
    required = {
        "swb": (Path(files["swb"]), VM_SWB_FILE),
        "projectFile": (Path(files["projectFile"]), VM_PROJECT_FILE),
        "groupFile": (Path(files["groupFile"]), VM_GROUP_FILE),
        "modelFile": (Path(files["modelFile"]), VM_MODEL_FILE),
    }

    file_results = []
    for _, (source_path, destination_path) in required.items():
        file_results.append(copy_local_file_to_vm(source_path, destination_path))

    ok = all(item["ok"] for item in file_results)
    synced_at = now_iso()
    project["status"]["syncedToSolidWorks"] = ok
    project["step"] = STEP_SYNCED if ok else STEP_GENERATED
    project["resultBaselineAt"] = synced_at
    project["lastSync"] = {
        "ok": ok,
        "syncedAt": synced_at,
        "files": file_results,
    }
    save_project_record(project)
    LOCAL_RESULT_HTML.unlink(missing_ok=True)
    return project["lastSync"]


def sync_project_file_to_vm(project: dict[str, Any]) -> dict[str, Any]:
    project_file = Path(project["files"]["projectFile"])
    result = copy_local_file_to_vm(project_file, VM_PROJECT_FILE)
    baseline = now_iso()
    project["resultBaselineAt"] = baseline
    project["status"]["syncedToSolidWorks"] = bool(result["ok"])
    project["step"] = STEP_SYNCED if result["ok"] else STEP_GENERATED
    project["lastSync"] = {
        "ok": bool(result["ok"]),
        "syncedAt": baseline,
        "files": [result],
    }
    save_project_record(project)
    LOCAL_RESULT_HTML.unlink(missing_ok=True)
    return result


def copy_vm_file_to_local(vm_path: str, local_path: Path) -> dict[str, Any]:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    destination_unc = local_path_to_mac_unc(local_path)
    ps_script = f"""
$src = @'
{vm_path}
'@
$dst = @'
{destination_unc}
'@
Copy-Item -LiteralPath $src -Destination $dst -Force
Write-Output 'COPIED'
"""
    result = prlctl_exec("powershell", "-NoProfile", "-Command", ps_script)
    return {
        "ok": result.returncode == 0 and local_path.exists(),
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
        "localPath": str(local_path),
    }


def latest_result_html_summary(
    after_iso: str | None = None,
    refresh_copy: bool = False,
) -> dict[str, Any] | None:
    ps_script = rf"""
$base = '{VM_PROJECT_ROOT}'
if (-not (Test-Path $base)) {{
  return
}}
$file = Get-ChildItem $base -Recurse -File | Where-Object {{ $_.Extension -in '.html', '.htm' }} | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
if ($null -eq $file) {{
  return
}}
$payload = [ordered]@{{
  fullName = $file.FullName
  name = $file.Name
  size = [int64]$file.Length
  lastWriteTime = $file.LastWriteTime.ToString('yyyy-MM-ddTHH:mm:ss')
  lastWriteTimeUtc = $file.LastWriteTimeUtc.ToString('o')
}}
$payload | ConvertTo-Json -Compress
"""
    result = prlctl_exec("powershell", "-NoProfile", "-Command", ps_script)
    if result.returncode != 0:
        return {
            "error": "Failed to query latest result HTML",
            "stdout": result.stdout.strip(),
            "stderr": result.stderr.strip(),
        }

    text = result.stdout.strip()
    if not text:
        return None

    payload = json.loads(text)
    if not is_after_threshold(payload.get("lastWriteTimeUtc"), after_iso):
        return None

    payload["url"] = "/result/latest.html"
    if refresh_copy:
        payload["cache"] = copy_vm_file_to_local(payload["fullName"], LOCAL_RESULT_HTML)
    return payload


def latest_finish_summary(after_iso: str | None = None) -> dict[str, Any] | None:
    ps_script = rf"""
$base = '{VM_RESULTS_ROOT}'
if (-not (Test-Path $base)) {{
  return
}}
$dir = Get-ChildItem $base -Directory | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
if ($null -eq $dir) {{
  return
}}
$xmlPath = Join-Path $dir.FullName ($dir.Name + '.xml')
if (-not (Test-Path $xmlPath)) {{
  return
}}
[xml]$xml = Get-Content $xmlPath
$vals = @{{}}
foreach ($c in $xml.Specification.Controls.Control) {{
  $vals[$c.Name] = [int]$c.Value
}}
$payload = [ordered]@{{
  specification = $dir.Name
  values = [ordered]@{{
    TableLength = $vals['TableLength']
    TableWidth = $vals['TableWidth']
    TableHeight = $vals['TableHeight']
    TopThickness = $vals['TopThickness']
  }}
  lastWriteTimeUtc = $dir.LastWriteTimeUtc.ToString('o')
}}
$payload | ConvertTo-Json -Compress
"""
    result = prlctl_exec("powershell", "-NoProfile", "-Command", ps_script)
    if result.returncode != 0:
        return {
            "error": "Failed to query latest Finish result",
            "stdout": result.stdout.strip(),
            "stderr": result.stderr.strip(),
        }
    text = result.stdout.strip()
    if not text:
        return None
    payload = json.loads(text)
    if not is_after_threshold(payload.get("lastWriteTimeUtc"), after_iso):
        return None
    return payload


def attempt_finish_trigger() -> dict[str, Any]:
    ps_script = r"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$result = [ordered]@{
  ok = $false
  reason = ''
  buttons = @()
}

$root = [System.Windows.Automation.AutomationElement]::RootElement
$windows = $root.FindAll(
  [System.Windows.Automation.TreeScope]::Children,
  [System.Windows.Automation.Condition]::TrueCondition
)

$target = $null
for ($i = 0; $i -lt $windows.Count; $i++) {
  $win = $windows.Item($i)
  if ($win.Current.Name -like '*DriveWorks Solo*') {
    $target = $win
    break
  }
}

if ($null -eq $target) {
  $result.reason = 'DriveWorks Solo window not found'
  $result | ConvertTo-Json -Compress
  return
}

$buttonCondition = New-Object System.Windows.Automation.PropertyCondition(
  [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
  [System.Windows.Automation.ControlType]::Button
)
$buttons = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, $buttonCondition)

$buttonNames = New-Object System.Collections.Generic.List[string]
$finishButton = $null
for ($i = 0; $i -lt $buttons.Count; $i++) {
  $button = $buttons.Item($i)
  $name = [string]$button.Current.Name
  if ($name) {
    [void]$buttonNames.Add($name)
  }
  if ($name -eq 'Finish') {
    $finishButton = $button
    break
  }
}
$result.buttons = $buttonNames | Select-Object -Unique

if ($null -eq $finishButton) {
  $result.reason = 'Finish button not exposed by UI Automation'
  $result | ConvertTo-Json -Compress
  return
}

$invokePattern = $finishButton.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
if ($null -eq $invokePattern) {
  $result.reason = 'Finish button has no InvokePattern'
  $result | ConvertTo-Json -Compress
  return
}

$invokePattern.Invoke()
$result.ok = $true
$result.reason = 'Finish button invoked'
$result | ConvertTo-Json -Compress
"""
    result = prlctl_exec("powershell", "-NoProfile", "-Command", ps_script)
    payload = {
        "ok": False,
        "reason": "Unknown error",
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }
    if result.returncode != 0:
        payload["reason"] = "PowerShell UI Automation failed"
        return payload
    if result.stdout.strip():
        try:
            parsed = json.loads(result.stdout.strip())
            payload.update(parsed)
        except json.JSONDecodeError:
            payload["reason"] = "Unable to parse UI Automation output"
    return payload


def current_project_controls_payload(project: dict[str, Any]) -> dict[str, Any]:
    if not project["status"].get("syncedToSolidWorks"):
        raise ValueError("Complete SolidWorks sync first.")
    project_file = Path(project["files"]["projectFile"])
    controls = read_project_controls(project_file)
    return {
        "ok": True,
        "project": project_summary(project),
        "projectFile": str(project_file),
        "vmProjectFile": VM_PROJECT_FILE,
        "updatedAt": now_iso(),
        "controls": [controls[name] for name in CONTROL_ORDER],
        "latestFinish": latest_finish_summary(after_iso=project.get("resultBaselineAt")),
        "latestResultHtml": latest_result_html_summary(after_iso=project.get("resultBaselineAt"), refresh_copy=False),
    }


def parse_multipart_form(raw: bytes, content_type: str) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    message = BytesParser(policy=EMAIL_POLICY).parsebytes(header + raw)
    fields: dict[str, str] = {}
    files: dict[str, dict[str, Any]] = {}

    for part in message.iter_parts():
        field_name = part.get_param("name", header="Content-Disposition")
        if not field_name:
            continue
        payload = part.get_payload(decode=True) or b""
        filename = part.get_filename()
        if filename:
            files[field_name] = {
                "filename": filename,
                "content": payload,
                "contentType": part.get_content_type(),
            }
        else:
            fields[field_name] = payload.decode("utf-8", errors="ignore").strip()
    return fields, files


class Handler(BaseHTTPRequestHandler):
    server_version = "DriveWorksWebBridge/2.0"

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/":
                self.serve_html()
                return
            if path == "/api/project-state":
                self.send_json(build_project_state_payload())
                return
            if path == "/api/project-controls":
                self.send_json(current_project_controls_payload(require_active_project()))
                return
            if path == "/api/latest-result-html":
                refresh = parse_qs(parsed.query).get("refresh", ["1"])[0] != "0"
                self.handle_latest_result_html(refresh)
                return
            if path == "/result/latest.html":
                self.serve_latest_result_html()
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
        except Exception as exc:  # noqa: BLE001
            self.send_json(
                {"ok": False, "error": str(exc), "updatedAt": now_iso()},
                status=HTTPStatus.BAD_REQUEST,
            )

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/upload-image":
                self.handle_upload_image()
                return
            if path == "/api/generate-project":
                self.handle_generate_project()
                return
            if path == "/api/sync-solidworks":
                self.handle_sync_solidworks()
                return
            if path == "/api/project-controls":
                self.handle_update_project_controls()
                return
            if path == "/api/finish":
                self.handle_finish_attempt()
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
        except Exception as exc:  # noqa: BLE001
            self.send_json(
                {"ok": False, "error": str(exc), "updatedAt": now_iso()},
                status=HTTPStatus.BAD_REQUEST,
            )

    def serve_html(self) -> None:
        html = HTML_PATH.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def serve_latest_result_html(self) -> None:
        project = require_active_project()
        if not project["status"].get("syncedToSolidWorks"):
            self.send_error(HTTPStatus.NOT_FOUND, "Project not synced")
            return

        summary = latest_result_html_summary(after_iso=project.get("resultBaselineAt"), refresh_copy=True)
        if not summary or not LOCAL_RESULT_HTML.exists():
            self.send_error(HTTPStatus.NOT_FOUND, "Latest result HTML not found")
            return

        html = LOCAL_RESULT_HTML.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def handle_upload_image(self) -> None:
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            raise ValueError("Upload must use multipart/form-data.")
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        fields, files = parse_multipart_form(raw, content_type)
        project_name = fields.get("projectName", "")
        image = files.get("image")
        if image is None:
            raise ValueError("Upload a source image.")

        project, created = create_project_from_upload(project_name, image["filename"], image["content"])
        payload = {
            "ok": True,
            "message": "Source image uploaded." if created else "Project loaded from Redis.",
            "loadedExisting": not created,
            "project": project_summary(project),
            "updatedAt": now_iso(),
        }
        self.send_json(payload)

    def handle_generate_project(self) -> None:
        project = generate_artifacts_for_project(require_active_project())
        payload = {
            "ok": True,
            "message": "Model and project files copied to the current project directory.",
            "project": project_summary(project),
            "updatedAt": now_iso(),
        }
        self.send_json(payload)

    def handle_sync_solidworks(self) -> None:
        project = require_active_project()
        sync_result = sync_project_artifacts_to_vm(project)
        payload = {
            "ok": bool(sync_result["ok"]),
            "message": "Synced to the SolidWorks target directory." if sync_result["ok"] else "SolidWorks sync failed.",
            "project": project_summary(project),
            "syncToVm": sync_result,
            "updatedAt": now_iso(),
        }
        self.send_json(payload, status=HTTPStatus.OK if sync_result["ok"] else HTTPStatus.BAD_GATEWAY)

    def handle_latest_result_html(self, refresh: bool) -> None:
        project = require_active_project()
        if not project["status"].get("syncedToSolidWorks"):
            self.send_json(
                {"ok": False, "error": "Complete SolidWorks sync first.", "updatedAt": now_iso()},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        summary = latest_result_html_summary(after_iso=project.get("resultBaselineAt"), refresh_copy=refresh)
        if summary is None:
            self.send_json(
                {"ok": False, "error": "No data yet", "updatedAt": now_iso()},
                status=HTTPStatus.NOT_FOUND,
            )
            return

        if isinstance(summary, dict) and summary.get("error"):
            self.send_json(
                {"ok": False, **summary, "updatedAt": now_iso()},
                status=HTTPStatus.BAD_GATEWAY,
            )
            return

        self.send_json({"ok": True, "resultHtml": summary, "updatedAt": now_iso()})

    def handle_update_project_controls(self) -> None:
        project = require_active_project()
        if not project["status"].get("syncedToSolidWorks"):
            raise ValueError("Complete SolidWorks sync first.")

        body = self.read_json_body()
        requested_values = body.get("values", {})
        project_file = Path(project["files"]["projectFile"])
        current_controls = read_project_controls(project_file)
        validated = validate_values(requested_values, current_controls)
        updated_controls = update_project_controls(project_file, validated)
        sync_result = sync_project_file_to_vm(project)
        payload = {
            "ok": True,
            "message": "Project parameters updated.",
            "project": project_summary(project),
            "controls": [updated_controls[name] for name in CONTROL_ORDER],
            "syncToVm": sync_result,
            "updatedAt": now_iso(),
            "latestFinish": latest_finish_summary(after_iso=project.get("resultBaselineAt")),
            "latestResultHtml": latest_result_html_summary(after_iso=project.get("resultBaselineAt"), refresh_copy=False),
        }
        self.send_json(payload, status=HTTPStatus.OK if sync_result["ok"] else HTTPStatus.BAD_GATEWAY)

    def handle_finish_attempt(self) -> None:
        project = require_active_project()
        if not project["status"].get("syncedToSolidWorks"):
            raise ValueError("Complete SolidWorks sync first.")
        payload = attempt_finish_trigger()
        payload["updatedAt"] = now_iso()
        self.send_json(payload)

    def read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("Invalid JSON body") from exc

    def send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{timestamp}] {self.address_string()} - {fmt % args}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("DW_WEB_BRIDGE_PORT", "8123")))
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"DriveWorks web bridge running at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
