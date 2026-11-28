from __future__ import annotations

from dataclasses import asdict, dataclass
import re
import time
from pathlib import Path

import jaydebeapi

from config import Settings


@dataclass(frozen=True)
class FolderItem:
    dig_id_tramite: int | None
    dig_tramite: str
    dig_anio: str
    dig_expediente: str
    fe_pla_aniomes: str
    dig_area_dep: str
    dig_path_repo: str
    remote_rel_path: str

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_target(value: str) -> tuple[str, int, str]:
    parts = value.split(":")
    if len(parts) != 3:
        raise ValueError(f"Target inválido: {value}. Se esperaba host:port:sid")
    host, port_s, sid = parts
    return host.strip(), int(port_s), sid.strip()


def _jdbc_url(host: str, port: int, sid: str) -> str:
    return f"jdbc:oracle:thin:@{host}:{port}:{sid}"


def oracle_diagnostics() -> dict:
    diagnostics: dict = {
        "targets": [],
        "jar": str(Path(Settings.ORACLE_JDBC_JAR).expanduser().resolve()),
        "user": Settings.ORACLE_USER,
        "owner": Settings.ORACLE_OWNER,
        "table": Settings.ORACLE_TABLE,
    }

    jar = Path(Settings.ORACLE_JDBC_JAR).expanduser().resolve()
    diagnostics["jar_exists"] = jar.exists()

    raw_targets = str(Settings.ORACLE_TARGETS or "").strip()
    for item in [x.strip() for x in raw_targets.split(",") if x.strip()]:
        try:
            host, port, sid = _parse_target(item)
        except Exception as exc:
            diagnostics["targets"].append({"target": item, "ok": False, "error": str(exc)})
            continue

        url = _jdbc_url(host, port, sid)
        started = time.perf_counter()
        try:
            conn = jaydebeapi.connect(
                "oracle.jdbc.OracleDriver",
                url,
                [Settings.ORACLE_USER, Settings.ORACLE_PASSWORD],
                jars=[str(jar)],
            )
            conn.close()
            diagnostics["targets"].append({"target": item, "url": url, "ok": True, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)})
        except Exception as exc:
            diagnostics["targets"].append({"target": item, "url": url, "ok": False, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1), "error": str(exc)})

    return diagnostics


def connect_with_failover():
    if not Settings.ORACLE_USER or not Settings.ORACLE_PASSWORD:
        raise RuntimeError("Faltan ORACLE_USER y ORACLE_PASSWORD")

    jar = Path(Settings.ORACLE_JDBC_JAR).expanduser().resolve()
    if not jar.exists():
        raise RuntimeError(f"No existe el jar Oracle: {jar}")

    raw_targets = str(Settings.ORACLE_TARGETS or "").strip()
    if not raw_targets:
        raise RuntimeError("Falta ORACLE_TARGETS")

    targets: list[tuple[str, int, str]] = []
    for item in raw_targets.split(","):
        item = item.strip()
        if item:
            targets.append(_parse_target(item))

    if not targets:
        raise RuntimeError("No hay targets Oracle válidos")

    driver = "oracle.jdbc.OracleDriver"
    last_exc = None

    for host, port, sid in targets:
        url = _jdbc_url(host, port, sid)
        try:
            conn = jaydebeapi.connect(
                driver,
                url,
                [Settings.ORACLE_USER, Settings.ORACLE_PASSWORD],
                jars=[str(jar)],
            )
            return conn
        except Exception as exc:
            last_exc = exc
            continue

    raise RuntimeError(f"No se pudo conectar a Oracle. Último error: {last_exc}")


class OracleAuthError(Exception):
    """Rechazo de credenciales por Oracle: no se debe reintentar en otro nodo."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# Errores de Oracle que significan "credenciales rechazadas". Ante ellos NO se
# prueba el siguiente nodo: cada intento fallido suma a FAILED_LOGIN_ATTEMPTS
# y bloquearía la cuenta real del usuario más rápido.
_AUTH_ERRORS = {
    "01017": "Usuario o clave incorrectos.",
    "01005": "Usuario o clave incorrectos.",
    "28000": "La cuenta de Oracle está bloqueada. Contacta al administrador.",
    "28001": "La clave de Oracle está vencida. Cámbiala antes de ingresar.",
}

_ORACLE_USERNAME_RE = re.compile(r"^[A-Z][A-Z0-9_$#]{0,127}$")


def _oracle_error_code(exc: BaseException) -> str | None:
    match = re.search(r"ORA-(\d{5})", str(exc))
    return match.group(1) if match else None


def authenticate_user(username: str, password: str, allowed_roles: list[str]) -> dict:
    """Valida usuario/clave contra Oracle y exige uno de los roles permitidos.

    Devuelve {"username": ..., "roles": [...]} si el acceso es válido.
    Lanza OracleAuthError si Oracle rechaza las credenciales o falta el rol,
    y RuntimeError si no se puede contactar ningún nodo.
    La clave solo se usa para abrir la conexión; nunca se guarda ni se registra.
    """
    user = (username or "").strip().upper()
    if not user or not password or not _ORACLE_USERNAME_RE.fullmatch(user):
        raise OracleAuthError("01017", _AUTH_ERRORS["01017"])
    if user == Settings.ORACLE_USER.upper():
        # La cuenta de servicio no entra por la web: si alguien la bloquea
        # probando claves, toda la aplicación deja de funcionar.
        raise OracleAuthError("SERVICE", "Esta cuenta no puede ingresar a la aplicación.")

    wanted = {r.strip().upper() for r in allowed_roles if r and r.strip()}
    if not wanted:
        raise RuntimeError("Falta LOGIN_ROLES en la configuración")

    jar = Path(Settings.ORACLE_JDBC_JAR).expanduser().resolve()
    if not jar.exists():
        raise RuntimeError(f"No existe el jar Oracle: {jar}")
    targets = [
        _parse_target(item.strip())
        for item in str(Settings.ORACLE_TARGETS or "").split(",")
        if item.strip()
    ]
    if not targets:
        raise RuntimeError("Falta ORACLE_TARGETS")

    conn = None
    last_exc: Exception | None = None
    for host, port, sid in targets:
        try:
            conn = jaydebeapi.connect(
                "oracle.jdbc.OracleDriver",
                _jdbc_url(host, port, sid),
                [user, password],
                jars=[str(jar)],
            )
            break
        except Exception as exc:
            code = _oracle_error_code(exc)
            if code in _AUTH_ERRORS:
                raise OracleAuthError(code, _AUTH_ERRORS[code]) from None
            last_exc = exc
    if conn is None:
        raise RuntimeError(f"No se pudo conectar a Oracle. Último error: {last_exc}")

    try:
        cur = conn.cursor()
        # USER_ROLE_PRIVS lista los roles concedidos aunque no estén activos
        # por defecto en la sesión (SPD_SFTP se concedió con DEFAULT_ROLE=NO).
        cur.execute("SELECT GRANTED_ROLE FROM USER_ROLE_PRIVS")
        granted = {str(row[0]).strip().upper() for row in cur.fetchall() if row and row[0]}
    finally:
        conn.close()

    matched = sorted(granted & wanted)
    if not matched:
        raise OracleAuthError("ROLE", "Tu usuario no tiene acceso a esta aplicación.")
    return {"username": user, "roles": matched}


def _fetch_items(
    where_clause: str,
    params: list[object],
    *,
    allow_null_dig_id_tramite: bool = False,
) -> list[FolderItem]:
    conn = connect_with_failover()
    try:
        cur = conn.cursor()
        dig_id_tramite_filter = (
            "" if allow_null_dig_id_tramite else "AND DIG_ID_TRAMITE IS NOT NULL"
        )
        dig_planillado_filter = (
            "" if allow_null_dig_id_tramite else "AND DIG_PLANILLADO = 'S'"
        )
        sql = f"""
            SELECT DISTINCT
                   DIG_ID_TRAMITE,
                   DIG_TRAMITE,
                   TRIM(NVL(DIG_ANIO, '')) AS DIG_ANIO,
                   TRIM(NVL(DIG_EXPEDIENTE, '')) AS DIG_EXPEDIENTE,
                   TRIM(NVL(FE_PLA_ANIOMES, '')) AS FE_PLA_ANIOMES,
                   TRIM(NVL(DIG_AREA_DEP, '')) AS DIG_AREA_DEP,
                   TRIM(NVL(DIG_PATH_REPO, '')) AS DIG_PATH_REPO
              FROM {Settings.ORACLE_OWNER}.{Settings.ORACLE_TABLE}
             WHERE {where_clause}
               {dig_id_tramite_filter}
               {dig_planillado_filter}
               AND DIG_TRAMITE IS NOT NULL
               AND (TRIM(DIG_ANIO) IS NOT NULL AND LENGTH(TRIM(DIG_ANIO)) > 0)
               AND (TRIM(DIG_EXPEDIENTE) IS NOT NULL AND LENGTH(TRIM(DIG_EXPEDIENTE)) > 0)
             ORDER BY DIG_ANIO, DIG_EXPEDIENTE, DIG_TRAMITE
        """
        cur.execute(sql, params)
        rows = cur.fetchall()
        out: list[FolderItem] = []
        for row in rows:
            if row[0] is None:
                dig_id_tramite = None
            else:
                try:
                    dig_id_tramite = int(str(row[0]).strip())
                except Exception:
                    continue

            dig_anio = str(row[2]).strip()
            dig_expediente = str(row[3]).strip()
            dig_tramite = str(row[1]).strip()
            out.append(
                FolderItem(
                    dig_id_tramite=dig_id_tramite,
                    dig_tramite=dig_tramite,
                    dig_anio=dig_anio,
                    dig_expediente=dig_expediente,
                    fe_pla_aniomes=str(row[4]).strip(),
                    dig_area_dep=str(row[5]).strip(),
                    dig_path_repo=str(row[6]).strip(),
                    remote_rel_path=f"{dig_anio}/{dig_expediente}/{dig_tramite}",
                )
            )
        return out
    finally:
        try:
            conn.close()
        except Exception:
            pass


def fetch_items_by_dig_id_tramite(dig_id_tramite: int) -> list[FolderItem]:
    return _fetch_items("DIG_ID_TRAMITE = ?", [int(dig_id_tramite)])


def fetch_items_by_dig_tramite(dig_tramite: str) -> list[FolderItem]:
    value = str(dig_tramite).strip()
    if not value:
        return []
    return _fetch_items("TRIM(DIG_TRAMITE) = ?", [value])


def fetch_items_by_label_objecion(label_objecion: str) -> list[FolderItem]:
    value = str(label_objecion).strip()
    if not value:
        return []
    return _fetch_items(
        "TRIM(LABEL_OBJECION) = ?",
        [value],
        allow_null_dig_id_tramite=True,
    )


def fetch_pending_objection_downloads() -> list[dict]:
    """Return saved, not-yet-processed selective objection downloads."""
    conn = connect_with_failover()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT d.ID_DESCARGA, d.LABEL_OBJECION, d.ESTADO, "
            "d.TOTAL_PLANILLAS, d.TOTAL_PDFS, d.FECHA_SOLICITUD, "
            "i.DIG_TRAMITE, i.GRUPO_OBJECION, i.NOMBRE_PDF "
            "FROM DIGITALIZACION.CD_DESCARGA_OBJECION d "
            "JOIN DIGITALIZACION.CD_DESCARGA_OBJECION_ITEM i "
            "ON i.ID_DESCARGA = d.ID_DESCARGA "
            "WHERE d.ESTADO IN ('PENDIENTE', 'ERROR') AND i.ESTADO = 'PENDIENTE' "
            "ORDER BY d.FECHA_SOLICITUD DESC, i.DIG_TRAMITE, i.NOMBRE_PDF"
        )
        grouped: dict[str, dict] = {}
        for row in cur.fetchall():
            if not row or not row[0]:
                continue
            key = str(row[1] or "")
            item = grouped.setdefault(key, {
                "id_descarga": str(row[0]),
                "label": str(row[1] or ""),
                "estado": str(row[2] or ""),
                "total_planillas": int(row[3] or 0),
                "total_pdfs": int(row[4] or 0),
                "fecha": str(row[5] or ""),
                "items": [],
                "request_ids": [],
            })
            if str(row[0]) not in item["request_ids"]:
                item["request_ids"].append(str(row[0]))
            item["items"].append({
                "tramite": str(row[6] or ""),
                "grupo": str(row[7] or "SIN_GRUPO"),
                "pdf": str(row[8] or ""),
            })
        return list(grouped.values())
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _repo_area_dirs() -> list[Path]:
    """Carpetas <año>/<área> del repositorio local, listadas una sola vez.

    Con ellas se comprueba cada PDF con una ruta directa (área/planilla/pdf) en vez de
    un glob("*/*/planilla/pdf") por archivo, que recorre todo el repositorio (~0,3 s
    cada uno) y hacía que la pantalla tardara minutos.
    """
    areas: list[Path] = []
    try:
        years = [p for p in Settings.LOCAL_REPO_ROOT.iterdir() if p.is_dir()]
    except OSError:
        return areas
    for year in years:
        try:
            areas.extend(p for p in year.iterdir() if p.is_dir())
        except OSError:
            continue
    return areas


def fetch_saved_objection_downloads(label_objecion: str) -> list[dict]:
    """Read the current selected PDFs for one label, regardless of download status."""
    label = str(label_objecion or "").strip()
    if not label:
        return []
    conn = connect_with_failover()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT d.LABEL_OBJECION, i.DIG_TRAMITE, i.GRUPO_OBJECION, i.NOMBRE_PDF "
            "FROM DIGITALIZACION.CD_DESCARGA_OBJECION d "
            "JOIN DIGITALIZACION.CD_DESCARGA_OBJECION_ITEM i ON i.ID_DESCARGA=d.ID_DESCARGA "
            "WHERE TRIM(d.LABEL_OBJECION)=TRIM(?) ORDER BY i.DIG_TRAMITE, i.NOMBRE_PDF",
            (label,),
        )
        seen = set()
        out = []
        area_dirs = _repo_area_dirs()
        for row in cur.fetchall():
            key = (str(row[1] or ""), str(row[2] or ""), str(row[3] or ""))
            if not row[1] or not row[3] or key in seen:
                continue
            # Keep every saved selection visible. The local mirror only determines
            # whether the selected PDF can currently be downloaded.
            pdf_name = Path(key[2]).name
            available = any(
                (area / key[0] / pdf_name).is_file() for area in area_dirs
            )
            seen.add(key)
            out.append({
                "label": str(row[0] or label),
                "tramite": key[0],
                "grupo": key[1],
                "pdf": key[2],
                "disponible": available,
            })
        return out
    finally:
        try:
            conn.close()
        except Exception:
            pass


def fetch_saved_objection_planillas(label_objecion: str, page: int = 1, page_size: int = 50) -> tuple[list[dict], int]:
    rows = fetch_saved_objection_downloads(label_objecion)
    groups = {}
    for row in rows:
        key = (row["tramite"], row["grupo"])
        group = groups.setdefault(key, {
            "tramite": key[0],
            "grupo": key[1],
            "pdfs": [],
            "pdfs_disponibles": 0,
        })
        group["pdfs"].append({"nombre": row["pdf"], "disponible": row["disponible"]})
        group["pdfs_disponibles"] += int(row["disponible"])
    ordered = sorted(groups.values(), key=lambda x: x["tramite"])
    page = max(1, int(page or 1))
    page_size = max(10, min(int(page_size or 50), 200))
    start = (page - 1) * page_size
    return ordered[start:start + page_size], len(ordered)


def fetch_items_by_fe_pla_aniomes(fe_pla_aniomes: str) -> list[FolderItem]:
    value = str(fe_pla_aniomes).strip()
    if not value:
        return []
    return _fetch_items("TRIM(FE_PLA_ANIOMES) = ?", [value])


def fetch_items_by_fe_pla_aniomes_and_area_dep(
    fe_pla_aniomes: str, area_dep: str
) -> list[FolderItem]:
    aniomes = str(fe_pla_aniomes).strip()
    area = str(area_dep).strip()
    if not aniomes or not area:
        return []
    return _fetch_items(
        "TRIM(FE_PLA_ANIOMES) = ? AND TRIM(DIG_AREA_DEP) = ?",
        [aniomes, area],
    )


def build_preview(search_mode: str, raw_value: str | int) -> dict:
    mode = (search_mode or "dig_id_tramite").strip()
    value = str(raw_value).strip()
    if mode == "dig_tramite":
        items = fetch_items_by_dig_tramite(value)
    elif mode == "label_objecion":
        items = fetch_items_by_label_objecion(value)
    else:
        mode = "dig_id_tramite"
        items = fetch_items_by_dig_id_tramite(int(value))
    return {"search_mode": mode, "search_value": value, "count": len(items), "items": [x.to_dict() for x in items]}
