import unittest

from fastapi.testclient import TestClient

from app import create_app


class AppFactoryTests(unittest.TestCase):
    """Routes are checked with real requests instead of walking app.routes:
    newer FastAPI keeps included routers as lazy entries without a `path`."""

    def setUp(self):
        # Not used as a context manager, so startup tasks (schedulers, watchers) do not run.
        self.client = TestClient(create_app())

    def test_create_app_has_expected_routes(self):
        for path in ("/chat", "/rooms", "/debug"):
            self.assertNotEqual(self.client.get(path).status_code, 404, path)

    def test_room_routes_are_registered(self):
        from app.config import settings

        saved = set(settings.allowed_rooms)
        try:
            self.assertNotIn(self.client.get("/rooms").status_code, (404, 405))
            self.assertEqual(self.client.get("/rooms/987654").status_code, 405)  # POST/DELETE only
            self.assertEqual(self.client.post("/rooms/987654").status_code, 200)
            self.assertIn(987654, settings.allowed_rooms)
            self.assertEqual(self.client.delete("/rooms/987654").status_code, 200)
            self.assertNotIn(987654, settings.allowed_rooms)
        finally:
            settings.allowed_rooms.clear()
            settings.allowed_rooms.update(saved)
