from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import oracle_client as oc  # noqa: E402
from config import Settings  # noqa: E402


class _FakeConn:
    def __init__(self, roles):
        self.roles = roles
        self.closed = False

    def cursor(self):
        conn = self

        class _Cur:
            def execute(self, sql, params=None):
                assert "USER_ROLE_PRIVS" in sql

            def fetchall(self):
                return [(r,) for r in conn.roles]

        return _Cur()

    def close(self):
        self.closed = True


class AuthenticateUserTests(unittest.TestCase):
    def setUp(self):
        self.jar = tempfile.NamedTemporaryFile(suffix=".jar")
        patches = [
            mock.patch.object(Settings, "ORACLE_JDBC_JAR", self.jar.name),
            mock.patch.object(Settings, "ORACLE_TARGETS", "h1:1521:a,h2:1521:b"),
            mock.patch.object(Settings, "ORACLE_USER", "DIGITALIZACION"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.jar.close)

    def _auth(self, user="usuario_prueba", pwd="x", roles=("SPD_SFTP", "SPD_AUDITOR")):
        return oc.authenticate_user(user, pwd, list(roles))

    def test_acceso_con_rol_permitido(self):
        conn = _FakeConn(["GENERAL", "SPD_LOGIN", "SPD_SFTP"])
        with mock.patch.object(oc.jaydebeapi, "connect", return_value=conn) as connect:
            result = self._auth()
        self.assertEqual(result, {"username": "USUARIO_PRUEBA", "roles": ["SPD_SFTP"]})
        self.assertEqual(connect.call_args.args[2], ["USUARIO_PRUEBA", "x"])
        self.assertTrue(conn.closed)

    def test_spd_login_solo_no_alcanza(self):
        conn = _FakeConn(["GENERAL", "SPD_LOGIN"])
        with mock.patch.object(oc.jaydebeapi, "connect", return_value=conn):
            with self.assertRaises(oc.OracleAuthError) as ctx:
                self._auth()
        self.assertEqual(ctx.exception.code, "ROLE")
        self.assertTrue(conn.closed)

    def test_clave_incorrecta_no_prueba_otro_nodo(self):
        err = Exception("java.sql.SQLException: ORA-01017: invalid username/password; logon denied")
        with mock.patch.object(oc.jaydebeapi, "connect", side_effect=err) as connect:
            with self.assertRaises(oc.OracleAuthError) as ctx:
                self._auth()
        self.assertEqual(ctx.exception.code, "01017")
        self.assertEqual(connect.call_count, 1)

    def test_cuenta_bloqueada_y_clave_vencida(self):
        for code in ("28000", "28001"):
            err = Exception(f"ORA-{code}: algo")
            with mock.patch.object(oc.jaydebeapi, "connect", side_effect=err):
                with self.assertRaises(oc.OracleAuthError) as ctx:
                    self._auth()
            self.assertEqual(ctx.exception.code, code)

    def test_falla_de_red_pasa_al_siguiente_nodo(self):
        conn = _FakeConn(["SPD_AUDITOR"])
        side = [Exception("IO Error: The Network Adapter could not establish the connection"), conn]
        with mock.patch.object(oc.jaydebeapi, "connect", side_effect=side) as connect:
            result = self._auth(user="AUDITOR_PRUEBA")
        self.assertEqual(result["roles"], ["SPD_AUDITOR"])
        self.assertEqual(connect.call_count, 2)

    def test_todos_los_nodos_caidos(self):
        err = Exception("IO Error: timeout")
        with mock.patch.object(oc.jaydebeapi, "connect", side_effect=err):
            with self.assertRaises(RuntimeError):
                self._auth()

    def test_cuenta_de_servicio_bloqueada_sin_conectar(self):
        with mock.patch.object(oc.jaydebeapi, "connect") as connect:
            with self.assertRaises(oc.OracleAuthError) as ctx:
                self._auth(user="digitalizacion")
        self.assertEqual(ctx.exception.code, "SERVICE")
        connect.assert_not_called()

    def test_usuario_invalido_o_vacio_sin_conectar(self):
        with mock.patch.object(oc.jaydebeapi, "connect") as connect:
            for user, pwd in (("", "x"), ("USUARIO", ""), ("a b", "x"), ("x'--", "x")):
                with self.assertRaises(oc.OracleAuthError):
                    self._auth(user=user, pwd=pwd)
        connect.assert_not_called()


class LoginRouteTests(unittest.TestCase):
    def setUp(self):
        import app as app_module

        self.app_module = app_module
        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

    def test_sesion_del_login_anterior_queda_invalidada(self):
        with self.client.session_transaction() as s:
            s["is_authenticated"] = True
            s["username"] = "usuario_viejo"
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

    def test_login_correcto_guarda_usuario_y_no_la_clave(self):
        ok = {"username": "USUARIO_PRUEBA", "roles": ["SPD_SFTP"]}
        with mock.patch.object(self.app_module, "authenticate_user", return_value=ok):
            resp = self.client.post("/login", data={"username": "usuario_prueba", "password": "secreta"})
        self.assertEqual(resp.status_code, 302)
        with self.client.session_transaction() as s:
            self.assertEqual(s["username"], "USUARIO_PRUEBA")
            self.assertEqual(s["auth_source"], "oracle")
            self.assertNotIn("secreta", repr(dict(s)))

    def test_login_rechazado_muestra_mensaje(self):
        err = oc.OracleAuthError("ROLE", "Tu usuario no tiene acceso a esta aplicación.")
        with mock.patch.object(self.app_module, "authenticate_user", side_effect=err):
            resp = self.client.post("/login", data={"username": "X", "password": "y"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("no tiene acceso", resp.get_data(as_text=True))
        with self.client.session_transaction() as s:
            self.assertNotIn("is_authenticated", s)


if __name__ == "__main__":
    unittest.main()
