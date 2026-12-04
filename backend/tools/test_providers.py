"""Run with `python -m unittest discover -s tools -p test_providers.py`."""

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from rq.job import JobStatus

from handler.providers.downloads import (
    filename_safe,
    http_download,
    publish_file,
    selected_torrent_file,
    torrent_download,
)
from handler.providers.extraction import (
    CollisionError,
    choose_extraction_plan,
    extract_archive_to_folder,
    publish_artifact,
)
from handler.providers.jobs import import_rom, scan_imported_rom, status
from handler.providers.mega import decrypt_file, xor
from handler.providers.minerva import (
    build_index,
    get_entry,
    index_status,
    parse_torrent,
    search_index,
)
from handler.providers.platforms import infer_content_kind, infer_platform
from handler.providers.sources import (
    download_url,
    parse_edge,
    parse_romstime,
    parse_vimm,
    romstime_options,
    search_all,
)
from utils.zip_cache import ensure_zipfile_writable


def encode(value):
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, list):
        return b"l" + b"".join(encode(item) for item in value) + b"e"
    return (
        b"d"
        + b"".join(encode(key) + encode(item) for key, item in sorted(value.items()))
        + b"e"
    )


class ProviderChecks(unittest.TestCase):
    def test_romstime_catalog_and_fresh_download_descriptors(self):
        import asyncio

        game_id = "44061ba4-51c2-44a3-83b3-b3a571dc108f"
        source_id = "df7aea7f-31a7-498b-8882-717e2c016351"
        version_id = "92b4bd38-fe13-44ac-8d1f-809c50bfb324"

        def page(field, rows):
            payload = json.dumps({field: rows})
            return (
                "<script>self.__next_f.push(" + json.dumps([1, payload]) + ")</script>"
            )

        catalog = page(
            "roms",
            [
                {
                    "id": game_id,
                    "title": "Mario Kart 7",
                    "platform": "Nintendo 3DS",
                    "display_region": "United States",
                    "computed_min_size_bytes": 100,
                }
            ],
        )
        item = parse_romstime(catalog)[0]
        self.assertEqual((item.platform, item.region, item.size), ("3ds", "USA", 100))
        versions = page(
            "regionalVersions",
            [
                {
                    "id": version_id,
                    "region_code": "USA",
                    "format": "3DS Format",
                    "crypto_state": "decrypted",
                    "filename": "Game.3ds",
                    "download_sources": [
                        {"id": source_id, "status": "active", "provider": "uploadg"},
                        {
                            "id": source_id,
                            "status": "active",
                            "provider": "moondl",
                            "part_group": "parts",
                        },
                        {"id": source_id, "status": "inactive", "provider": "moondl"},
                        {"id": source_id, "status": "active", "provider": "unknown"},
                    ],
                }
            ],
        )
        with patch(
            "handler.providers.sources.fetch_text",
            AsyncMock(return_value=(versions, {})),
        ):
            expanded = asyncio.run(romstime_options(item))
        self.assertEqual(len(expanded.options), 1)
        selected = expanded.options[0]
        self.assertIn("USA · 3DS Format · decrypted", selected.label)
        self.assertIn("versionId=" + version_id, selected.url)
        self.assertIn("sourceId=" + source_id, selected.url)
        self.assertEqual(selected.method, "http")
        self.assertEqual(selected.filename, "")
        download_url(selected.url)
        download_url("https://worker.romstime.com/dl/" + source_id)
        download_url("https://ms215.moondl.com/d/token/Game.3ds")
        with self.assertRaises(ValueError):
            download_url("https://worker.romstime.com.evil.test/dl/file")
        with self.assertRaises(ValueError):
            parse_romstime("<html>Verification required</html>")

    def test_imported_rom_uses_unmatched_metadata_scan(self):
        from handler.scan_handler import ScanType

        with (
            patch(
                "tasks.scheduled.scan_library.enabled_metadata_sources",
                return_value=["ss"],
            ),
            patch("handler.redis_handler.scan_queue.enqueue") as enqueue,
        ):
            enqueue.return_value.get_status.return_value = JobStatus.FINISHED
            scan_imported_rom(7, 42)
        self.assertEqual(enqueue.call_args.kwargs["roms_ids"], [42])
        self.assertEqual(enqueue.call_args.kwargs["scan_type"], ScanType.UNMATCHED)

    def test_archive_import_extracts_then_scans_registered_rom(self):
        library = self.root / "library"
        library.mkdir()
        staging = self.root / "http"
        staging.mkdir()
        events = []
        result = {
            "id": "axekin:game",
            "provider": "axekin",
            "name": "Game",
            "source_url": "https://example.org/game",
            "options": [
                {
                    "label": "HTTP",
                    "method": "http",
                    "url": "https://example.org/game.zip",
                }
            ],
        }

        def download(_url, path, _report, **_kwargs):
            path.write_bytes(b"archive")
            return "Game.zip"

        def extract(_source, destination, **_kwargs):
            self.assertEqual(_source.name, "Game.zip")
            output = destination / "Game.3ds"
            output.write_bytes(b"rom")
            events.append("extracted")
            return output

        def scan(_platform_id, _rom_id):
            self.assertEqual((library / "Game.3ds").read_bytes(), b"rom")
            events.append("scanned")

        platform = Mock(id=7, fs_slug="n3ds")
        reports = []
        with (
            patch("handler.providers.jobs.PROVIDER_DOWNLOAD_PATH", str(self.root)),
            patch("handler.providers.jobs.http_download", side_effect=download),
            patch(
                "handler.providers.jobs._list_archive_file_members",
                return_value=[("Game.3ds", 3)],
            ),
            patch(
                "handler.providers.jobs.extract_largest_archive_member",
                side_effect=extract,
            ),
            patch(
                "handler.providers.jobs.register_rom",
                new_callable=AsyncMock,
                return_value=42,
            ),
            patch("handler.providers.jobs.scan_imported_rom", side_effect=scan),
            patch(
                "handler.database.db_platform_handler.get_platform",
                return_value=platform,
            ),
            patch(
                "handler.filesystem.fs_rom_handler.get_roms_upload_path",
                return_value="/roms/n3ds",
            ),
            patch(
                "handler.filesystem.fs_rom_handler.validate_path", return_value=library
            ),
        ):
            import_rom(
                {"result": result, "option": 0, "platform_id": 7},
                lambda **values: reports.append(values),
            )

        self.assertEqual(events, ["extracted", "scanned"])
        self.assertEqual(reports[-1]["rom_id"], 42)
        self.assertFalse((library / "Game.zip").exists())
        self.assertFalse((staging / "axekin_game").exists())

    def test_torrent_storage_error_fails_promptly_and_stops_transfer(self):
        requests = []

        def respond(request):
            requests.append(request.url.path)
            if request.url.path.endswith("auth/login"):
                return httpx.Response(200, text="Ok.")
            if request.url.path.endswith("torrents/info"):
                return httpx.Response(
                    200, json=[{"category": "romm-providers", "state": "error"}]
                )
            if request.url.path.endswith("torrents/files"):
                return httpx.Response(
                    200,
                    json=[{"name": "Game.gba", "size": 12, "index": 0, "progress": 0}],
                )
            return httpx.Response(200)

        client = httpx.Client(
            base_url="http://qbit.test/api/v2/", transport=httpx.MockTransport(respond)
        )
        with (
            patch("handler.providers.downloads.httpx.Client", return_value=client),
            patch(
                "handler.providers.downloads.PROVIDER_QBITTORRENT_URL",
                "http://qbit.test",
            ),
            patch("handler.providers.downloads.PROVIDER_DOWNLOAD_PATH", str(self.root)),
            patch(
                "handler.providers.downloads.time.sleep",
                side_effect=AssertionError("Unexpected wait"),
            ),
            self.assertRaisesRegex(ValueError, "permissions"),
        ):
            torrent_download(
                {"info_hash": "0" * 40, "file_path": "Game.gba", "size": 12},
                lambda **_: None,
            )
        self.assertEqual(requests.count("/api/v2/torrents/stop"), 2)

    def test_worker_failure_is_not_hidden_by_stale_progress(self):
        job = Mock()
        job.id = "interrupted"
        job.get_meta.return_value = {"kind": "download", "state": "started"}
        job.get_status.return_value = JobStatus.FAILED
        self.assertEqual(status(job).state, "failed")
        job.get_meta.return_value = {"kind": "download"}
        job.get_status.return_value = JobStatus.DEFERRED
        self.assertEqual(status(job).state, "deferred")

    def setUp(self):
        ensure_zipfile_writable()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.info = {
            b"name": b"Nintendo - Game Boy Advance",
            b"piece length": 16384,
            b"pieces": bytes(20),
            b"files": [
                {b"length": 3, b"path": [b"../unsafe.gba"]},
                {b"length": 12, b"path": ["Pokémon - Emerald (USA).gba".encode()]},
                {b"length": 15, b"path": [b"Super Mario (Europe).gba"]},
            ],
        }
        self.torrent = encode({b"info": self.info})
        self.bundle = self.root / "bundle.zip"
        with zipfile.ZipFile(self.bundle, "w") as archive:
            archive.writestr(
                "Minerva_Myrient - Nintendo - Game Boy Advance.torrent", self.torrent
            )

    def test_exact_info_hash_and_bad_path_preserves_indices(self):
        identity, _, files = parse_torrent(self.torrent)
        self.assertEqual(
            identity, hashlib.sha1(encode(self.info), usedforsecurity=False).hexdigest()
        )
        self.assertEqual(files[0], ("", 3))
        self.assertEqual(files[1][0], "Pokémon - Emerald (USA).gba")
        for invalid in (b"", b"d4:infod", self.torrent + b"junk", b"d4:infoi4ee"):
            with self.assertRaises(ValueError):
                parse_torrent(invalid)

    def test_search_refresh_checkpoint_and_last_good_snapshot(self):
        root = self.root / "index"
        self.assertEqual(build_index(self.bundle, lambda **_: None, root), 2)
        result = search_index("pokemon emerald", "gba", "USA", 1, 20, root)
        self.assertEqual(result.total, 1)
        self.assertEqual(get_entry(result.items[0].id, root)["file_index"], 1)
        self.assertEqual(search_index('" OR *', "", "", 1, 20, root).total, 0)
        self.assertEqual(search_index("", "gba", "Europe", 1, 20, root).total, 1)

        def interrupt(**_):
            raise RuntimeError("interrupted")

        with self.assertRaises(RuntimeError):
            build_index(self.bundle, interrupt, root)
        self.assertTrue(index_status(root)["index_ready"])
        self.assertEqual(search_index("pokemon", "", "", 1, 20, root).total, 1)
        self.assertEqual(build_index(self.bundle, lambda **_: None, root), 2)

    def test_exact_torrent_file_does_not_trust_order(self):
        entry = {"file_path": "Game.gba", "size": 12, "file_index": 0}
        files = [
            {"index": 0, "name": "set/Other.gba", "size": 12},
            {"index": 5, "name": "set/Game.gba", "size": 12},
        ]
        self.assertEqual(selected_torrent_file(files, entry)["index"], 5)
        with self.assertRaises(ValueError):
            selected_torrent_file(files + [files[1]], entry)
        with self.assertRaises(ValueError):
            selected_torrent_file([{**files[1], "size": 13}], entry)

    def test_download_boundary(self):
        for url in (
            "http://edgeemu.net/game",
            "https://edgeemu.net.evil.test/game",
            "https://user@edgeemu.net/game",
            "https://127.0.0.1/game",
            "https://edgeemu.net:444/game",
        ):
            with self.assertRaises(ValueError):
                download_url(url)
        self.assertEqual(
            download_url("https://edgeemu.net/download/gba/Game.zip"),
            "https://edgeemu.net/download/gba/Game.zip",
        )
        for name in (
            "../game.gba",
            "..\\game.gba",
            "CON.zip",
            "x:stream",
            "x\n.gba",
            "NUL",
            "game. ",
        ):
            with self.assertRaises(ValueError):
                filename_safe(name)

    def test_publish_no_overwrite_and_cancel_cleanup(self):
        source = self.root / "source"
        source.write_bytes(b"preserve-me")
        destination = self.root / "game.gba"
        destination.write_bytes(b"original")
        with self.assertRaises(FileExistsError):
            publish_file(source, destination, lambda **_: None)
        self.assertEqual(destination.read_bytes(), b"original")
        destination.unlink()

        def interrupt(**_):
            raise RuntimeError("cancelled")

        with self.assertRaises(RuntimeError):
            publish_file(source, destination, interrupt)
        self.assertFalse(destination.exists())
        self.assertEqual(list(self.root.glob("*.provider-part")), [])
        publish_file(source, destination, lambda **_: None)
        self.assertEqual(destination.read_bytes(), b"preserve-me")

    def test_provider_html_contracts(self):
        edge = '<details><summary>Game (USA)</summary>system: <span>Nintendo Game Boy Advance</span><a href="/download/gba/Game%20(USA).zip">download</a></details>'
        result = parse_edge(edge)[0]
        self.assertEqual(result.platform, "gba")
        self.assertEqual(result.filename, "Game (USA).zip")
        self.assertEqual(result.options[0].method, "http")
        vimm = '<tr><td>Nintendo 64</td><td><a href="/vault/999999" style="display:none">9</a><a href= "/vault/1234">Example &amp; Game</a></td></tr>'
        self.assertEqual(parse_vimm(vimm)[0].name, "Example & Game")

    def test_http_resume_and_redirect_boundary(self):
        data = b"z" * (2 * 1024**2 + 3)
        target = self.root / "download"
        requests = []

        def respond(request):
            requests.append(request)
            offset = int(request.headers.get("range", "bytes=0-")[6:-1])
            headers = {
                "etag": '"stable"',
                "content-type": "application/octet-stream",
                "content-disposition": 'attachment; filename="Game.zip"',
            }
            if offset:
                headers["content-range"] = f"bytes {offset}-{len(data) - 1}/{len(data)}"
            return httpx.Response(
                206 if offset else 200, headers=headers, content=data[offset:]
            )

        def interrupt(**_):
            raise RuntimeError("cancelled")

        with patch(
            "handler.providers.downloads.create_httpx_client",
            side_effect=lambda: httpx.Client(transport=httpx.MockTransport(respond)),
        ):
            with self.assertRaises(RuntimeError):
                http_download("https://edgeemu.net/game", target, interrupt)
            self.assertEqual(target.stat().st_size, 1024**2)
            self.assertEqual(
                http_download("https://edgeemu.net/game", target, lambda **_: None),
                "Game.zip",
            )
        self.assertEqual(requests[1].headers["if-range"], '"stable"')
        self.assertEqual(target.read_bytes(), data)

        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    302, headers={"location": "https://127.0.0.1/private"}
                )
            )
        )
        with (
            patch(
                "handler.providers.downloads.create_httpx_client", return_value=client
            ),
            self.assertRaises(ValueError),
        ):
            http_download(
                "https://edgeemu.net/redirect", self.root / "redirect", lambda **_: None
            )

    def test_mega_chunk_boundary_vectors_and_tampering(self):
        # Meta-MAC vectors generated independently with Node's crypto implementation.
        aes_key = bytes.fromhex("00112233445566778899aabbccddeeff")
        nonce = bytes.fromhex("1020304050607080")
        for length, expected_mac in (
            (4718592, "3fda167929217462"),
            (4718595, "cfe33b66094dc9da"),
        ):
            plain = (bytes(range(251)) * (length // 251 + 1))[:length]
            trailer = nonce + bytes.fromhex(expected_mac)
            node_key = xor(aes_key, trailer) + trailer
            cipher = Cipher(
                algorithms.AES(aes_key), modes.CTR(nonce + bytes(8))
            ).encryptor()
            encrypted = cipher.update(plain) + cipher.finalize()
            source, destination = self.root / "encrypted", self.root / "decrypted"
            source.write_bytes(encrypted)
            decrypt_file(source, destination, node_key, lambda **_: None)
            self.assertEqual(destination.read_bytes(), plain)
            source.write_bytes(encrypted[:-1] + bytes([encrypted[-1] ^ 1]))
            with self.assertRaises(ValueError):
                decrypt_file(source, destination, node_key, lambda **_: None)
            self.assertFalse(destination.exists())

    def test_smart_extraction_plan_for_xbox360_dlc_multifile_and_arcade(self):
        # Xbox 360 STFS opaque 40-char hex DLC should extract to a titled folder.
        dlc_plan = choose_extraction_plan(
            "Forza Motorsport 4 - Limited Collector's Edition Pack.zip",
            [("00000002/94C659329A894CFA993A7812251D576B679DA1894D", 366_800_000)],
            platform_slug="xbox360",
        )
        self.assertEqual(dlc_plan.strategy, "folder")
        self.assertEqual(
            dlc_plan.target_name,
            "Forza Motorsport 4 - Limited Collector's Edition Pack",
        )

        # Bare top-level opaque hex hash also wraps in a titled folder.
        bare_hex = choose_extraction_plan(
            "Forza Motorsport 4 - Launch Track Pack.zip",
            [("D1DADAA63AB240414B1F622085D1F510E88B69664D", 170_100_000)],
            platform_slug="xbox360",
        )
        self.assertEqual(bare_hex.strategy, "folder")
        self.assertEqual(bare_hex.target_name, "Forza Motorsport 4 - Launch Track Pack")

        # Multi-file .cue + .bin extracts to folder instead of failing.
        cue_plan = choose_extraction_plan(
            "Castlevania (USA).zip",
            [("Castlevania (USA).cue", 512), ("Castlevania (USA) (Track 1).bin", 500_000)],
            platform_slug="psx",
        )
        self.assertEqual(cue_plan.strategy, "folder")
        self.assertEqual(cue_plan.target_name, "Castlevania (USA)")

        # Arcade ROMsets remain archived.
        arcade_plan = choose_extraction_plan(
            "mslug.zip", [("201-p1.p1", 1024)], platform_slug="arcade"
        )
        self.assertEqual(arcade_plan.strategy, "keep_archive")
        self.assertEqual(arcade_plan.target_name, "mslug.zip")

        # Standard single-ROM archive extracts the single ROM file.
        single_plan = choose_extraction_plan(
            "Pokemon Emerald (USA).zip",
            [("Pokemon Emerald (USA).gba", 16_777_216), ("readme.txt", 128)],
            platform_slug="gba",
        )
        self.assertEqual(single_plan.strategy, "single")
        self.assertEqual(single_plan.target_name, "Pokemon Emerald (USA).gba")

    def test_extract_folder_and_publish_collision_policies(self):
        archive = self.root / "Forza DLC.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("wrapper/00000002/94C659329A894CFA993A7812251D576B679DA1894D", b"stfs")
            zf.writestr("__MACOSX/._junk", b"junk")

        dest_folder = self.root / "out" / "Forza DLC"
        extract_archive_to_folder(archive, dest_folder)
        self.assertEqual(
            (dest_folder / "00000002" / "94C659329A894CFA993A7812251D576B679DA1894D").read_bytes(),
            b"stfs",
        )
        self.assertFalse((dest_folder / "__MACOSX").exists())

        lib = self.root / "lib"
        first = publish_artifact(dest_folder, lib, "Forza DLC", lambda **_: None)
        self.assertEqual(first.name, "Forza DLC")

        with self.assertRaises(CollisionError):
            publish_artifact(
                dest_folder, lib, "Forza DLC", lambda **_: None, collision_policy="skip"
            )

        renamed = publish_artifact(
            dest_folder, lib, "Forza DLC", lambda **_: None, collision_policy="rename"
        )
        self.assertEqual(renamed.name, "Forza DLC (2)")

        (dest_folder / "00000002" / "94C659329A894CFA993A7812251D576B679DA1894D").write_bytes(
            b"stfs-v2"
        )
        replaced = publish_artifact(
            dest_folder, lib, "Forza DLC", lambda **_: None, collision_policy="overwrite"
        )
        self.assertEqual(replaced.name, "Forza DLC")
        self.assertEqual(
            (lib / "Forza DLC" / "00000002" / "94C659329A894CFA993A7812251D576B679DA1894D").read_bytes(),
            b"stfs-v2",
        )

    def test_content_kind_and_platform_aliases(self):
        self.assertEqual(
            infer_content_kind("Forza Motorsport 4 - Porsche Expansion Pack.zip"),
            "dlc",
        )
        self.assertEqual(
            infer_content_kind("Forza Horizon (World) (v4) (Title Update).zip"),
            "update",
        )
        self.assertEqual(infer_content_kind("Mario Kart 7 (USA).3ds"), "game")
        self.assertEqual(infer_platform("Nintendo Switch NSW"), "switch")
        self.assertEqual(infer_platform("GCN GameCube"), "ngc")
        self.assertEqual(infer_platform("PSX"), "psx")

    def test_http_download_retries_transient_503(self):
        calls = 0

        def respond(_request):
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(503)
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/octet-stream",
                    "content-length": "4",
                },
                content=b"roms",
            )

        target = self.root / "retry-file"
        with (
            patch(
                "handler.providers.downloads.create_httpx_client",
                side_effect=lambda: httpx.Client(transport=httpx.MockTransport(respond)),
            ),
            patch("handler.providers.downloads.time.sleep"),
        ):
            name = http_download(
                "https://edgeemu.net/download/Game.gba",
                target,
                lambda **_: None,
                max_attempts=3,
            )
        self.assertEqual(calls, 2)
        self.assertEqual(name, "Game.gba")
        self.assertEqual(target.read_bytes(), b"roms")

    def test_search_all_returns_partial_results_when_provider_fails(self):
        import asyncio
        from endpoints.responses.providers import ProviderResult, ProviderSearch

        async def fake_minerva(*_args, **_kwargs):
            return ProviderSearch(
                items=[
                    ProviderResult(
                        id="minerva:1:0",
                        provider="minerva",
                        name="Forza Motorsport 4",
                        platform="xbox360",
                        source_url="https://cdn.minerva-archive.org/torrents/",
                    )
                ],
                total=1,
                page=1,
                limit=20,
            )

        async def fake_web(provider, *_args, **_kwargs):
            if provider == "vimm":
                raise ValueError("Vimm requires browser verification")
            return ProviderSearch(items=[], total=0, page=1, limit=20)

        with patch("handler.providers.sources.search", side_effect=fake_web):
            res = asyncio.run(
                search_all(fake_minerva, "forza", "", "", 1, 20, index_ready=True)
            )
        self.assertEqual(len(res.items), 1)
        by_provider = {s.provider: s.status for s in res.provider_statuses}
        self.assertEqual(by_provider["minerva"], "ok")
        self.assertEqual(by_provider["vimm"], "blocked")


if __name__ == "__main__":
    unittest.main()
