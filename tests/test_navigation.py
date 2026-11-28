from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402

_LINK_RE = re.compile(r'(?:href|action)="(/[^"]*)"')


class PrefijoNginxTests(unittest.TestCase):
    """nginx publica la app en /sftp/; "/" es la app de Digitalización."""

    def setUp(self):
        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()
        with self.client.session_transaction() as s:
            s.update(is_authenticated=True, auth_source="oracle", username="X")

    def _links(self, headers=None):
        html = self.client.get("/admin", headers=headers or {}).get_data(as_text=True)
        return set(_LINK_RE.findall(html))

    def test_via_nginx_todos_los_enlaces_llevan_prefijo(self):
        links = self._links({"X-Forwarded-Prefix": "/sftp"})
        self.assertIn("/sftp/", links)  # INICIO ya no apunta a "/" (Digitalización)
        self.assertIn("/sftp/logout", links)
        self.assertTrue(links)
        self.assertEqual([l for l in links if not l.startswith("/sftp/")], [])

    def test_acceso_directo_sin_prefijo(self):
        links = self._links()
        self.assertIn("/", links)
        self.assertFalse(any(l.startswith("/sftp") for l in links))

    def test_cabecera_invalida_se_ignora(self):
        for bad in ("javascript:alert(1)", "//evil.example", '/a"onmouseover=x', "/sftp/../x"):
            links = self._links({"X-Forwarded-Prefix": bad})
            self.assertIn("/", links, bad)
            self.assertFalse(any(bad in l for l in links), bad)

    def test_redirecciones_sin_prefijo_para_no_duplicarlo_en_nginx(self):
        # nginx (proxy_redirect / /sftp/) ya agrega el prefijo a Location.
        r = self.client.get("/logout", headers={"X-Forwarded-Prefix": "/sftp"})
        self.assertEqual(r.headers["Location"], "/login")


if __name__ == "__main__":
    unittest.main()
