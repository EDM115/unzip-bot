import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

with (
    patch.dict(os.environ, APP_ID="1", BOT_OWNER="42", LOGS_CHANNEL="-1", API_HASH="test", BOT_TOKEN="1:test", MONGODB_URL="mongodb://localhost"),
    patch("logging.FileHandler", return_value=logging.NullHandler()),
):
    from unzipbot.modules import callbacks
    from unzipbot.modules.ext_script import ext_helper, up_helper


class ThumbnailTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = self.root / "42"
        self.enterContext(patch.object(callbacks.Config, "DOWNLOAD_LOCATION", str(self.root)))
        for name in ("add_ongoing_task", "set_ongoing_task_log_message_id", "del_ongoing_task", "send_url_logs", "send_file"):
            self.enterContext(patch.object(callbacks, name, new_callable=AsyncMock))

        self.bot = AsyncMock()
        self.message = AsyncMock()
        self.message.document = SimpleNamespace(file_name="original.txt", file_size=4)
        self.query = SimpleNamespace(from_user=SimpleNamespace(id=42), data="extract_file|tg_file|thumbrename", message=AsyncMock(), answer=AsyncMock())
        self.query.message.reply_to_message = self.message

    def download(self, file_name, **kwargs):
        Path(file_name).write_bytes(b"data")
        return file_name

    async def test_invalid_replies_stop_before_download(self):
        for reply in (None, "", "  ", ".", "..", "../file", "/file", r"folder\file", "dir%2Ffile", "%2e%2e", "a\x00b"):
            with self.subTest(reply=reply):
                self.bot.ask.return_value.text = reply
                await callbacks.unzip_cb(self.bot, self.query)
                self.message.download.assert_not_awaited()
                callbacks.send_file.assert_not_awaited()
                callbacks.del_ongoing_task.assert_awaited_once_with(42)
                callbacks.del_ongoing_task.reset_mock()
                self.assertFalse(self.workspace.exists())

    async def test_existing_workspace_is_untouched(self):
        self.workspace.mkdir()
        existing = self.workspace / "taken"
        existing.write_bytes(b"keep")
        self.bot.ask.return_value.text = existing.name
        await callbacks.unzip_cb(self.bot, self.query)
        self.message.download.assert_not_awaited()
        callbacks.send_file.assert_not_awaited()
        self.assertEqual(existing.read_bytes(), b"keep")

    async def test_symlinked_workspace_is_untouched(self):
        other = self.root / "43"
        other.mkdir()
        self.workspace.symlink_to(other, target_is_directory=True)
        self.bot.ask.return_value.text = "new.txt"
        await callbacks.unzip_cb(self.bot, self.query)
        self.message.download.assert_not_awaited()
        callbacks.send_file.assert_not_awaited()
        self.assertTrue(self.workspace.is_symlink())
        self.assertEqual(list(other.iterdir()), [])

    async def test_rename_only_changes_the_filename(self):
        self.message.document.file_name = "42"
        self.message.download.side_effect = self.download
        self.bot.ask.return_value.text = "résumé 1.txt"
        await callbacks.unzip_cb(self.bot, self.query)
        expected = str(self.workspace / "résumé 1.txt")
        self.assertEqual(self.message.download.await_args.kwargs["file_name"], expected)
        self.assertEqual(callbacks.send_file.await_args.kwargs["doc_f"], expected)
        self.assertFalse(self.workspace.exists())

    async def test_thumbnail_only_keeps_sanitized_original_name(self):
        self.query.data = "extract_file|tg_file|thumb"
        self.message.document.file_name = "folder/original.txt"
        self.message.download.side_effect = self.download
        await callbacks.unzip_cb(self.bot, self.query)
        self.bot.ask.assert_not_awaited()
        self.assertEqual(callbacks.send_file.await_args.kwargs["doc_f"], str(self.workspace / "original.txt"))

    async def test_url_rename_uses_the_same_path_for_download_and_upload(self):
        self.query.data = "extract_file|url|thumbrename"
        self.message.text = "https://example.org/original.zip"
        self.bot.ask.return_value.text = "renamed.txt"
        with (
            patch.object(callbacks, "ClientSession") as client,
            patch.object(callbacks, "download_with_progress") as download,
            patch.object(callbacks, "get_zip_http") as open_zip,
        ):
            session = client.return_value.__aenter__.return_value
            session.head.return_value.headers = {}
            session.get.return_value = SimpleNamespace(status=200, headers={"content-type": "application/zip", "accept-ranges": "bytes", "content-length": "4"})
            download.side_effect = lambda path, **kwargs: self.download(path)
            await callbacks.unzip_cb(self.bot, self.query)
        open_zip.assert_not_called()
        expected = str(self.workspace / "renamed.txt")
        self.assertEqual(download.await_args.kwargs["path"], expected)
        self.assertEqual(callbacks.send_file.await_args.kwargs["doc_f"], expected)
        self.assertFalse(self.workspace.exists())

    async def test_telegram_link_uses_the_document_rename_flow(self):
        self.query.data = "extract_file|url|thumbrename"
        self.message.text = "https://t.me/example/123"
        self.bot.get_messages.return_value = self.message
        self.message.download.side_effect = self.download
        self.bot.ask.return_value.text = "renamed.txt"
        await callbacks.unzip_cb(self.bot, self.query)
        self.assertEqual(callbacks.send_file.await_args.kwargs["doc_f"], str(self.workspace / "renamed.txt"))
        callbacks.del_ongoing_task.assert_awaited_once_with(42)

    async def test_download_error_releases_the_workspace_and_task(self):
        self.bot.ask.return_value.text = "renamed.txt"
        self.message.download.side_effect = OSError("download failed")
        await callbacks.unzip_cb(self.bot, self.query)
        callbacks.send_file.assert_not_awaited()
        callbacks.del_ongoing_task.assert_awaited_once_with(42)
        self.assertFalse(self.workspace.exists())

    async def test_failed_upload_does_not_remove_files_or_directories(self):
        self.workspace.mkdir()
        document = self.workspace / "upload.txt"
        document.write_bytes(b"data")
        self.bot.send_document.side_effect = OSError("upload failed")
        with (
            patch.object(up_helper, "get_upload_mode", return_value="doc"),
            patch.object(up_helper, "thumb_exists", return_value=False),
            self.assertLogs(up_helper.LOGGER, level="ERROR"),
        ):
            sent = await up_helper.send_file(self.bot, 42, str(document), self.query)
        self.assertFalse(sent)
        self.query.answer.assert_awaited_once()
        self.assertEqual(document.read_bytes(), b"data")

    async def test_split_cleanup_only_removes_the_current_workspace(self):
        other = self.root / "43"
        other.mkdir()
        self.message.download.side_effect = self.download
        self.bot.ask.return_value.text = "42"

        async def split(iinput, ooutput, size):
            part = Path(ooutput + ".001")
            part.write_bytes(b"part")
            return [str(part)]

        with patch.object(callbacks.Config, "TG_MAX_SIZE", 2), patch.object(callbacks, "split_files", side_effect=split):
            await callbacks.unzip_cb(self.bot, self.query)

        part = Path(callbacks.send_file.await_args.kwargs["doc_f"])
        self.assertTrue(part.is_relative_to(self.workspace))
        self.assertEqual(part.name, "42.001")
        self.assertFalse(self.workspace.exists())
        self.assertTrue(other.is_dir())

    async def test_split_output_stays_in_its_directory_when_name_matches_user_id(self):
        source = self.root / "source"
        source.write_bytes(b"data")
        splitdir = self.root / "split" / "42"
        splitdir.mkdir(parents=True)
        part = splitdir / "42.001"
        part.touch()
        (splitdir.parent / "other").touch()
        with patch.object(ext_helper, "run_shell_cmds"):
            parts = await ext_helper.split_files(str(source), str(splitdir / "42"), 2)
        self.assertEqual(parts, [str(part)])
