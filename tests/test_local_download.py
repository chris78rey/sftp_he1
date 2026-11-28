from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sftp_download as sd  # noqa: E402
from config import Settings  # noqa: E402
from oracle_client import FolderItem  # noqa: E402


def _item(tramite: str, expediente: str = "EXP1") -> FolderItem:
    return FolderItem(
        dig_id_tramite=18070, dig_tramite=tramite, dig_anio="2026", dig_expediente=expediente,
        fe_pla_aniomes="202604", dig_area_dep="HSP03", dig_path_repo="",
        remote_rel_path=f"2026/{expediente}/{tramite}",
    )


class DescargaLocalTests(unittest.TestCase):
    """La única fuente es el repositorio local (el SFTP espejo se dio de baja)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.repo = base / "repo"
        self.out = base / "out"
        tramite = self.repo / "2026" / "EXP1" / "T100"
        (tramite / "sub").mkdir(parents=True)
        (tramite / "a.pdf").write_bytes(b"%PDF-1 a")
        (tramite / "sub" / "b.PDF").write_bytes(b"%PDF-1 bb")
        (tramite / "notas.txt").write_text("no se copia")
        for p in (
            mock.patch.object(Settings, "LOCAL_REPO_ROOT", self.repo),
            mock.patch.object(Settings, "DOWNLOAD_OUTPUT_ROOT", self.out),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_copia_pdfs_reporta_faltantes_y_arma_zip(self):
        items = [_item("T100"), _item("T999")]  # T999 no existe en el repositorio
        with mock.patch.object(sd, "fetch_items_by_dig_id_tramite", return_value=items):
            # Aunque alguien pida "sftp", se usa el repositorio local.
            report = sd.run_download("dig_id_tramite", "18070", source_mode="sftp")

        self.assertEqual(report["source_mode"], "local")
        self.assertEqual((report["expected_folders"], report["found_folders"], report["missing_folders"]), (2, 1, 1))
        self.assertEqual(report["total_files"], 2)
        self.assertEqual(report["missing"][0]["dig_tramite"], "T999")

        with zipfile.ZipFile(report["zip_path"]) as zf:
            names = set(zf.namelist())
        self.assertIn("T100/a.pdf", names)
        self.assertIn("T100/sub/b.PDF", names)
        self.assertIn("T999/", names)  # carpeta vacía para cuadrar con Oracle
        self.assertFalse(any(n.endswith(".txt") for n in names))

        manifest = json.loads(Path(report["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["remote_base_requested"], str(self.repo))


class DiagnosticoTests(unittest.TestCase):
    def test_diagnostico_sin_sftp(self):
        import app as app_module

        client = app_module.app.test_client()
        with client.session_transaction() as s:
            s.update(is_authenticated=True, auth_source="oracle", username="X")
        with mock.patch.object(app_module, "oracle_diagnostics", return_value={"ok": True}):
            data = client.get("/diagnostics").get_json()
        self.assertEqual(data, {"oracle": {"ok": True}})


if __name__ == "__main__":
    unittest.main()
