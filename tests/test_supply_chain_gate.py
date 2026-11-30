import ast
from pathlib import Path
import re
import tempfile
import unittest
from scripts.verify_deployment_supply_chain import DOCKERFILES, deployment_supply_chain_errors

ROOT = Path(__file__).resolve().parents[1]


class DeploymentSupplyChainGateTests(unittest.TestCase):
    def fixture(self, root):
        for relative in ('runtime_owner/deployment/Dockerfile.clean', 'runtime_owner/deployment/oracle_services.Dockerfile'):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('FROM python:3.14-slim@sha256:' + 'a' * 64 + '\nRUN pip install --require-hashes -r lock\n')
        for relative in ('requirements.services.lock', 'requirements.host.lock', 'monitoring/requirements-monitoring.lock',
                         'runtime_owner/deployment/requirements.owner.lock', 'runtime_owner/deployment/requirements.build.lock'):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('package==1.2 --hash=sha256:' + 'b' * 64 + '\n')
        (root / 'deploy').mkdir()
        (root / 'deploy/install_monitoring.sh').write_text('pip install --require-hashes -r lock\n')

    def test_complete_oracle_source_pin_contract_passes_without_root_dockerfiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            self.assertEqual(deployment_supply_chain_errors(root), [])

    def test_mutable_image_and_unhashed_requirement_fail_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            (root / 'runtime_owner/deployment/Dockerfile.clean').write_text('FROM python:3.14-slim\nRUN pip install --require-hashes -r lock\n')
            (root / 'requirements.services.lock').write_text('requests==1.0\n')
            errors = deployment_supply_chain_errors(root)
            self.assertEqual(len(errors), 2)
            self.assertTrue(any('base image' in error for error in errors))
            self.assertTrue(any('without sha256 hashes' in error for error in errors))

    def test_valid_hash_does_not_hide_a_malformed_second_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            lock = root / 'requirements.services.lock'
            lock.write_text(lock.read_text().strip() + ' --hash=sha256:broken\n')
            self.assertTrue(any('malformed' in error for error in deployment_supply_chain_errors(root)))

    def test_missing_and_empty_locks_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            (root / 'requirements.services.lock').unlink()
            (root / 'requirements.host.lock').write_text('')
            self.assertEqual(len(deployment_supply_chain_errors(root)), 2)

    def test_current_oracle_tree_passes(self):
        self.assertEqual(deployment_supply_chain_errors(ROOT), [])

    def test_both_builders_pin_every_staged_debian_library(self):
        staging = ROOT / 'runtime_owner/deployment/stage_runtime.py'
        module = ast.parse(staging.read_text(encoding='utf-8'))
        assignment = next(node for node in module.body
                          if isinstance(node, ast.Assign)
                          and any(isinstance(target, ast.Name) and target.id == 'packages'
                                  for target in node.targets))
        packages = ast.literal_eval(assignment.value)
        pins = []
        for relative in DOCKERFILES:
            source = (ROOT / relative).read_text(encoding='utf-8').replace('\\\n', ' ')
            installs = re.findall(r'\bapt-get\b[^&\n]*?\binstall -y --no-install-recommends ([^&\n]+)', source)
            arguments = ' '.join(installs).split()
            versions = {}
            for package in packages:
                with self.subTest(dockerfile=relative, package=package):
                    matches = [arg for arg in arguments if arg.split('=', 1)[0] == package]
                    self.assertEqual(len(matches), 1)
                    self.assertRegex(matches[0], r'=\d[\dA-Za-z.+:~-]*$')
                    versions[package] = matches[0].split('=', 1)[1]
            pins.append(versions)
        self.assertEqual(pins[0], pins[1])

    def test_both_builds_use_signed_bookworm_snapshots_without_mirror_fallback(self):
        path = ROOT / 'runtime_owner/deployment/debian-bookworm.sources'
        self.assertTrue(path.is_file(), 'missing the shared Debian snapshot sources')
        stanzas = [
            dict(line.split(': ', 1) for line in block.splitlines() if not line.startswith('#'))
            for block in path.read_text(encoding='utf-8').strip().split('\n\n')
        ]
        self.assertEqual(len(stanzas), 2)
        for stanza, archive, suites in zip(stanzas, ('debian', 'debian-security'),
                                           ('bookworm bookworm-updates', 'bookworm-security')):
            uri = stanza.pop('URIs')
            self.assertRegex(uri, rf'^https://snapshot\.debian\.org/archive/{archive}/\d{{8}}T\d{{6}}Z/$')
            self.assertEqual(stanza, {
                'Types': 'deb',
                'Suites': suites,
                'Components': 'main',
                'Signed-By': '/usr/share/keyrings/debian-archive-keyring.gpg',
                'Check-Valid-Until': 'no',
            })
        for relative in DOCKERFILES:
            source = (ROOT / relative).read_text(encoding='utf-8')
            for stage in ('native', 'builder'):
                with self.subTest(dockerfile=relative, stage=stage):
                    contents = source.split(f' AS {stage}\n', 1)[1].split('\nFROM ', 1)[0]
                    copy = 'COPY debian-bookworm.sources /tmp/debian-bookworm.sources'
                    self.assertLess(contents.index(copy), contents.index('apt-get'))
                    commands = re.findall(r'\bapt-get\b[^&\n]+', contents.replace('\\\n', ' '))
                    self.assertEqual(len(commands), 2)
                    for command in commands:
                        self.assertIn('Dir::Etc::sourcelist=/tmp/debian-bookworm.sources', command)
                        self.assertIn('Dir::Etc::sourceparts=-', command)
