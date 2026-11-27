import datetime
import json
import tempfile
import unittest
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from scripts import update_temperatures as weather


def item(current, low=None, high=None):
    return {
        "current": {"temperature_2m": current},
        "daily": {"temperature_2m_min": [low], "temperature_2m_max": [high]},
    }


def response(body, status=200, retry_after=None):
    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode()
    if retry_after is not None:
        resp.headers["Retry-After"] = retry_after
    return resp


def feature(code, old=41):
    return {"properties": {
        "cod_ibge": str(code), "lat": -20, "lon": -44, "temp_atual": old,
        "temp_min": old, "temp_max": old, "atualizado_em": "2026-11-13T00:00:00+00:00",
    }}


class WeatherTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.output = Path(root.name) / "map.geojson"
        self.previous = b'{"existing_snapshot":true}'
        self.output.write_bytes(self.previous)
        self.session = Mock()
        self.base = {"type": "FeatureCollection", "features": [feature(1, 16), feature(2)]}
        self.addCleanup(patch.stopall)
        patch.object(weather, "GEOJSON_PATH", str(self.output)).start()
        patch.object(weather, "ensure_base_geojson", return_value=self.base).start()
        patch.object(weather.requests, "Session").start().return_value.__enter__.return_value = self.session
        self.sleep = patch.object(weather.time, "sleep").start()
        patch.object(weather.random, "uniform", return_value=0).start()

    def test_rate_limit_honors_retry_after_and_retries_serially(self):
        self.session.get.side_effect = [
            response({}, 429, "45"), response(item(23, 17, 30)), response(item(24, 16, 29)),
        ]
        weather.update_all_counties(batch_size=1)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [45, 7])
        self.assertEqual(self.session.get.call_count, 3)
        self.assertEqual(json.loads(self.output.read_text())["metadata"]["status_ultima_coleta"], "ok")

    def test_retry_after_parses_http_date(self):
        retry_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=50)
        self.assertGreater(weather.retry_after_seconds(format_datetime(retry_at, usegmt=True)), 48)
        self.assertLessEqual(weather.retry_after_seconds(format_datetime(retry_at, usegmt=True)), 50)
        self.assertEqual(weather.retry_after_seconds("invalid"), 0)

    def test_long_retry_after_keeps_existing_file_without_retrying_early(self):
        self.session.get.return_value = response({}, 429, "600")
        with self.assertRaises(requests.HTTPError):
            weather.update_all_counties()
        self.assertEqual(self.session.get.call_count, 1)
        self.sleep.assert_not_called()
        self.assertEqual(self.output.read_bytes(), self.previous)

    def test_429_retries_are_bounded(self):
        self.session.get.return_value = response({}, 429)
        with self.assertRaises(requests.HTTPError):
            weather.update_all_counties()
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [30, 60])
        self.assertEqual(self.session.get.call_count, 3)
        self.assertEqual(self.output.read_bytes(), self.previous)

    def test_nonretryable_error_is_not_retried(self):
        self.session.get.return_value = response({}, 400)
        with self.assertRaises(requests.HTTPError):
            weather.update_all_counties()
        self.assertEqual(self.session.get.call_count, 1)
        self.sleep.assert_not_called()

    def test_short_payload_keeps_existing_file(self):
        self.session.get.return_value = response([item(23, 17, 29)])
        with self.assertRaisesRegex(ValueError, "um resultado por município"):
            weather.update_all_counties()
        self.assertEqual(self.output.read_bytes(), self.previous)

    def test_partial_payload_has_no_stale_values_and_no_invented_daily_metrics(self):
        self.session.get.return_value = response([item(23, 17), item(None)])
        weather.update_all_counties()
        data = json.loads(self.output.read_text())
        first, second = [row["properties"] for row in data["features"]]
        self.assertEqual(first["temp_atual"], 23)
        self.assertIsNone(first["temp_max"])
        self.assertEqual(first["status_coleta"], "parcial")
        self.assertEqual(second["status_coleta"], "sem_dados")
        for field in ("temp_atual", "temp_min", "temp_max", "atualizado_em"):
            self.assertIsNone(second[field])
        self.assertEqual(data["metadata"]["status_ultima_coleta"], "parcial")
        self.assertEqual(data["metadata"]["municipios_atualizados_com_sucesso"], 1)
        self.assertEqual(data["metadata"]["resumo_estadual"]["temp_atual_max"], 23)
        self.assertIsNone(data["metadata"]["resumo_estadual"]["temp_max_absoluta"])

    def test_no_usable_values_preserves_previous_snapshot(self):
        self.session.get.return_value = response([item(None), item(None)])
        with self.assertRaisesRegex(ValueError, "snapshot anterior preservado"):
            weather.update_all_counties()
        self.assertEqual(self.output.read_bytes(), self.previous)

    def test_nonfinite_temperature_is_not_published(self):
        self.session.get.return_value = response([item(float("nan"), 1, 3), item(10, 9, 11)])
        weather.update_all_counties()
        first = json.loads(self.output.read_text())["features"][0]["properties"]
        self.assertIsNone(first["temp_atual"])

    def test_failed_write_keeps_the_existing_snapshot_and_cleans_up(self):
        with self.assertRaises(ValueError):
            weather.save_geojson({"value": float("nan")})
        self.assertEqual(self.output.read_bytes(), self.previous)
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])
