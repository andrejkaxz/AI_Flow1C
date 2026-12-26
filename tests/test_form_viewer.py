from __future__ import annotations

import hashlib
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from flow1c import form_viewer, form_viewer_install, storage
from flow1c.errors import WorkflowError
from flow1c.workflow import state
import test_flow1c as fixtures

flow1c = fixtures.flow1c


class FormViewerTests(unittest.TestCase):
    setUp = fixtures.NaturalLanguageGateTests.setUp
    tearDown = fixtures.NaturalLanguageGateTests.tearDown

    def call(self, expected: int = 0, **request: object) -> dict:
        output = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(request))), redirect_stdout(output):
            code = flow1c.main(["form-preview", "--json-stdin"])
        self.assertEqual(code, expected, output.getvalue())
        return json.loads(output.getvalue())

    def test_consultation_lists_and_renders_the_configured_form(self) -> None:
        source_root = self.root / "Выгрузка"
        source_root.mkdir()
        (source_root / "Configuration.xml").write_text("<configuration/>")
        form = source_root / "Documents/ЗаказКлиента/Forms/ФормаДокумента/Ext/Form.xml"
        form.parent.mkdir(parents=True)
        form.write_bytes(b"<form/>")
        storage.write_json(self.root / ".flow1c.local.json", {"configuration_path": str(source_root)})
        gate = state.new_gate("consultation", None, "READY", product_root=self.root, mode="explore")
        request = {"gate_id": gate["gate_id"], "object": "Документ.ЗаказКлиента"}
        listed = self.call(**request, action="list")
        self.assertEqual(listed["forms"], [{
            "form": "ФормаДокумента", "source_path": form.relative_to(source_root).as_posix()
        }])
        receipt_hash = storage.sha256(form)
        with patch.object(form_viewer, "render", return_value=(b"test preview", receipt_hash, "0.2.4")) as render:
            result = self.call(**request, action="render", form="ФормаДокумента")
            render.assert_called_once_with(self.root, source_root.resolve(), form.resolve())
            self.call(2, **request, action="edit", form="ФормаДокумента")
            self.call(2, **request, action="render", form="../ДругаяФорма")
            self.call(2, **request, action="render", form="ФормаДокумента", arguments={"path": "C:/file"})
        self.assertEqual(result["object"], "Документ.ЗаказКлиента")
        self.assertEqual(result["source_sha256"], receipt_hash)
        self.assertEqual(Path(result["preview_path"]).read_bytes(), b"test preview")
        self.assertEqual(form.read_bytes(), b"<form/>")

    def test_preview_requires_a_consultation_gate(self) -> None:
        gate = state.new_gate("query-analysis", None, "READY", product_root=self.root, mode="explore")
        failure = self.call(2, gate_id=gate["gate_id"], action="list", object="Документ.ЗаказКлиента")
        self.assertEqual(failure["state"], "BLOCKED")

    def test_invalid_logical_object_and_remote_preview_are_rejected(self) -> None:
        with self.assertRaises(WorkflowError):
            form_viewer.form_paths(self.root, "Document.../outside")
        source = self.root / "Form.xml"
        with self.assertRaises(WorkflowError):
            form_viewer.preview_url({"result": {"structuredContent": {
                "kind": "managed-form", "resolvedPath": str(source), "previewUrl": "https://example.com/form"
            }}}, source)


class FormViewerInstallTests(unittest.TestCase):
    def test_verified_install_is_reused_and_rejects_a_modified_download(self) -> None:
        with TemporaryDirectory() as path:
            root = Path(path)
            archive = io.BytesIO()
            binary = b"fixture executable"
            with ZipFile(archive, "w") as package:
                package.writestr(form_viewer_install.EXECUTABLE, binary)
                package.writestr("app/LICENSE", "fixture license")
            data = archive.getvalue()
            manifest = {
                "version": "0.2.4",
                "url": "https://github.com/alonehobo/BslEdit/releases/download/v2.1.0/1c-form-viewer-native-0.2.4-win-x64.zip",
                "archive_sha256": hashlib.sha256(data).hexdigest(),
                "executable_sha256": hashlib.sha256(binary).hexdigest(),
            }
            storage.write_json(root / "config/form-viewer.json", manifest)
            config = b'{"configuration_path":"existing export"}'
            (root / ".flow1c.local.json").write_bytes(config)
            with patch.object(form_viewer_install, "supported_platform", return_value=True):
                with patch.object(form_viewer_install.urllib.request, "urlopen", return_value=io.BytesIO(b"damaged")):
                    with self.assertRaises(WorkflowError):
                        form_viewer_install.ensure(root)
                    self.assertFalse(form_viewer_install.installation(root, manifest).exists())
                with patch.object(form_viewer_install.urllib.request, "urlopen", return_value=io.BytesIO(data)) as download:
                    self.assertEqual(form_viewer_install.ensure(root)["state"], "INSTALLED")
                    self.assertEqual(form_viewer_install.ensure(root, offline=True)["state"], "CURRENT")
                    download.assert_called_once()
            self.assertEqual((root / ".flow1c.local.json").read_bytes(), config)
            self.assertEqual(form_viewer_install.installation(root, manifest).read_bytes(), binary)
