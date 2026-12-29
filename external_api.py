import hashlib
import json
import os
import re
from pathlib import Path

import aiohttp
from aiohttp import web

ROOT = Path(os.getenv("PATCH_ROOT", "/var/www/patches")).resolve()
VALIDATE_URL = os.getenv("VALIDATE_URL", "https://bypass7proxy.vercel.app/api/public/validate")
APPLICATION_ID = os.environ["APPLICATION_ID"]
APPLICATION_KEY = os.environ["APPLICATION_KEY"]
MAX_BYTES = 25 * 1024 * 1024
IP_BINDINGS_PATH = Path(os.getenv("IP_BINDINGS_PATH", "/opt/external-api/ip-bindings.json"))


def clean_text(value):
    """Corrige mojibake comum sem alterar nomes que já estão em UTF-8."""
    text = str(value).replace("▒", "Á")
    replacements = {
        "MÁGICA": "MÁGICA",
        "CABEÁA": "CABEÇA",
        "PESCOÁO": "PESCOÇO",
        "BARRIGA": "BARRIGA",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    if any(token in text for token in ("Ã", "Â", "�")):
        try:
            text = text.encode("latin1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return " ".join(text.split())


def character_name(path):
    """Usa a pasta do personagem como subtítulo dos arquivos TXT."""
    if "TXT" not in path.name.upper() and "TEXTUR" not in str(path).upper():
        return None
    for parent in path.parents:
        name = parent.name.strip()
        upper = name.upper()
        if name and upper not in {ROOT.name.upper(), "TXT", "TEXTURAS", "TEXTURAS AP FFTH"} and "TEXTUR" not in upper:
            return clean_text(name)
    return None


def display_name(raw_name, character=None):
    name = clean_text(raw_name.rsplit(".", 1)[0])
    name = re.sub(r"\s*-\s*BYPASS7PROXY(?:\.3105|\.3106)?$", "", name, flags=re.IGNORECASE).strip()
    if character and name.upper().startswith("TXT "):
        # O personagem vem da pasta, não do filename. Assim o catálogo não
        # confunde TXT EXPLICIT7 com o personagem SANTINO, por exemplo.
        suffix = re.sub(r"^TXT\s*", "", name, flags=re.IGNORECASE).strip()
        name = f"TXT {clean_text(character)} - {suffix}" if suffix else f"TXT {clean_text(character)}"
    return name


def character_from_name(name):
    if not name.upper().startswith("TXT "):
        return None
    value = re.sub(r"^TXT\s*", "", name, flags=re.IGNORECASE)
    value = re.sub(r"\s+FFT$", "", value, flags=re.IGNORECASE).strip()
    return value or None


def files():
    rows = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in (".3105", ".3106"):
            continue
        raw = path.name
        upper = raw.upper()
        category = "TXT" if "TXT" in upper or "TEXTUR" in str(path).upper() else ("FF Max" if "FFMAX" in upper or "FFMX" in upper else "FFTH")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        character = character_name(path) or character_from_name(display_name(raw))
        shown_name = display_name(raw, character)
        description = f"Personagem: {character}" if character else "Patch externo"
        rows.append({"id": digest[:20], "name": shown_name, "character": character, "category": category, "description": description, "version": None, "status": "ativo", "risk": False, "sha256": digest, "path": path})
    return rows


def credentials(request):
    return request.headers.get("X-License-Key", ""), request.headers.get("X-Device-ID", "")


def request_ip(request):
    forwarded = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    peer = request.transport.get_extra_info("peername") if request.transport else None
    return str(peer[0] if isinstance(peer, tuple) else peer or "unknown")


def read_ip_bindings():
    try:
        value = json.loads(IP_BINDINGS_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def bind_or_reject_ip(key, ip):
    if not key or not ip or ip == "unknown":
        return True
    bindings = read_ip_bindings()
    previous = bindings.get(key)
    if previous and previous != ip:
        return False
    if previous == ip:
        return True
    bindings[key] = ip
    try:
        IP_BINDINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = IP_BINDINGS_PATH.with_suffix(".tmp")
        temp.write_text(json.dumps(bindings, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(IP_BINDINGS_PATH)
    except OSError:
        # Não derruba o serviço se o diretório ainda não estiver criado.
        pass
    return True


async def validate(key, hwid):
    if not key or not hwid:
        return None
    payload = {"key": key, "hwid": hwid, "application_id": APPLICATION_ID}
    headers = {"X-Application-Key": APPLICATION_KEY, "Authorization": f"Bearer {APPLICATION_KEY}"}
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(VALIDATE_URL, json=payload, headers=headers) as response:
            data = await response.json(content_type=None)
            return data if response.status < 400 else None


def valid_response(data):
    if not isinstance(data, dict):
        return False
    if data.get("valid") is True or data.get("ok") is True:
        return True
    status = str(data.get("status", "")).lower()
    return status in {"active", "valid", "ok", "authorized", "approved"}


async def public_validate(request):
    try:
        body = await request.json()
        key, hwid = body.get("key", ""), body.get("hwid", "")
        data = await validate(key, hwid)
        if valid_response(data) and not bind_or_reject_ip(key, request_ip(request)):
            return web.json_response({"valid": False, "status": "ip_changed", "code": "ip_changed", "message": "O IP deste dispositivo mudou. Informe uma nova key."}, status=200)
        return web.json_response(data or {"valid": False, "status": "invalid_key"}, status=200)
    except Exception:
        return web.json_response({"valid": False, "status": "offline"}, status=502)


async def authorized(request):
    key, hwid = credentials(request)
    data = await validate(key, hwid)
    if not valid_response(data):
        raise web.HTTPUnauthorized(text=json.dumps({"code": "invalid_key"}), content_type="application/json")
    if not bind_or_reject_ip(key, request_ip(request)):
        raise web.HTTPUnauthorized(text=json.dumps({"code": "ip_changed", "message": "O IP deste dispositivo mudou. Informe uma nova key."}), content_type="application/json")


async def catalog(request):
    await authorized(request)
    items = []
    for row in files():
        item = {k: v for k, v in row.items() if k not in {"path"}}
        items.append(item)
    return web.json_response({"patches": items, "categories": [{"id": "FFTH", "name": "FFTH"}, {"id": "FF Max", "name": "FF Max"}, {"id": "TXT", "name": "TXT"}]})


async def announcements(request):
    await authorized(request)
    return web.json_response({"announcements": []})


async def patch_file(request):
    await authorized(request)
    patch_id = request.match_info["id"]
    row = next((r for r in files() if r["id"] == patch_id), None)
    if not row:
        raise web.HTTPNotFound()
    data = row["path"].read_bytes()
    if len(data) > MAX_BYTES:
        raise web.HTTPRequestEntityTooLarge()
    return web.Response(body=data, content_type="application/octet-stream", headers={"Cache-Control": "no-store"})


app = web.Application(client_max_size=MAX_BYTES)
app.add_routes([
    web.post("/api/public/validate", public_validate),
    web.get("/api/mobile/catalog", catalog),
    web.get("/api/mobile/announcements", announcements),
    web.get("/api/mobile/patches/{id}/file", patch_file),
])
web.run_app(app, host="127.0.0.1", port=int(os.getenv("PORT", "3000")))
