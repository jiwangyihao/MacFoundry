"""External Runtime deployment never builds/signs an App or changes application state."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('runtime_deployment',ROOT/'Scripts/deploy_runtime.py')
deployment=importlib.util.module_from_spec(spec);spec.loader.exec_module(deployment)


class RuntimeOnlyDeploymentTests(unittest.TestCase):
    def test_runtime_update_never_changes_signed_bundle_or_external_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'source';install=root/'installed'
            code=source/'Runtime/ew_framework';code.mkdir(parents=True)
            (code/'__init__.py').write_text('')
            (code/'ewctl.py').write_text('VERSION=2\n')
            app=install/'MacFoundry.app/Contents';app.mkdir(parents=True)
            for name,data in [('MacOS/MacFoundry',b'signed-executable'),('_CodeSignature/CodeResources',b'resource-seal')]:
                path=app/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
            for name in ('admission.json','zero_slot_policy.json','com.macfoundry.dock-watch.plist'):(install/name).write_bytes(name.encode())
            before={str(path.relative_to(install)):path.read_bytes() for path in install.rglob('*') if path.is_file()}
            changed=deployment.deploy_runtime(source,install)
            self.assertIn('ewctl.py',changed)
            self.assertEqual((install/'Runtime/ew_framework/ewctl.py').read_text(),'VERSION=2\n')
            for path,data in before.items():self.assertEqual((install/path).read_bytes(),data)
            self.assertEqual(deployment.deploy_runtime(source,install),[])

    def test_embedded_destination_and_invalid_code_are_rejected_before_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);code=root/'source/Runtime/ew_framework';code.mkdir(parents=True)
            (code/'__init__.py').write_text('')
            with self.assertRaises(ValueError):deployment.deploy_runtime(root/'source',root/'Main.app/Contents/Resources/runtime')
            (code/'broken.py').write_text('def broken(')
            with self.assertRaises(SyntaxError):deployment.deploy_runtime(root/'source',root/'external')
            self.assertFalse((root/'external').exists())


if __name__=='__main__':unittest.main()
