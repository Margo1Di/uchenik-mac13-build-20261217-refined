from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
import zipfile
from unittest.mock import patch

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-bak-")

from uchenik.backup import create_backup, list_backups, restore_backup  # noqa: E402
from uchenik.paths import data_dir  # noqa: E402
from uchenik.store import connect  # noqa: E402


class BackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="uchenik-bak-case-")
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, UCHENIK_HOME=temporary.name, UCHENIK_VAULT="memory")
        env.start()
        self.addCleanup(env.stop)

    def test_backup_roundtrip_does_not_copy_keys(self):
        db = connect()
        db.execute("CREATE TABLE IF NOT EXISTS marker(note TEXT)")
        db.execute("INSERT INTO marker(note) VALUES ('занятие-порог')")
        db.commit()
        db.close()
        key = data_dir() / "provider.key"
        key.write_text("secret-key", encoding="utf-8")
        frames = data_dir() / "captures"
        frames.mkdir()
        (frames / "urok-1.png").write_bytes(b"\x89PNG-frame")
        (frames / "telegram.api").write_text("not-a-frame", encoding="utf-8")
        made = create_backup()
        self.assertEqual(made["status"], "completed")
        self.assertEqual(made["integrity"], "ok")
        names = list_backups()["backups"]
        self.assertIn(made["name"], names)
        live = data_dir() / "uchenik.sqlite"
        live.write_bytes(b"replaced")
        (data_dir() / "captures" / "urok-1.png").unlink()
        restored = restore_backup(made["name"])
        self.assertEqual(restored["status"], "completed")
        self.assertFalse(restored["live_replaced"])
        self.assertEqual(live.read_bytes(), b"replaced")
        opened = __import__("sqlite3").connect(data_dir() / "instances" / restored["instance_id"] / "uchenik.sqlite")
        note = opened.execute("SELECT note FROM marker").fetchone()[0]
        opened.close()
        self.assertEqual(note, "занятие-порог")
        self.assertEqual((data_dir() / "instances" / restored["instance_id"] / "captures" / "urok-1.png").read_bytes(), b"\x89PNG-frame")
        self.assertFalse((data_dir() / "backups" / "provider.key").exists())
        copied = list((data_dir() / "backups").glob("uchenik-*-frames/*"))
        self.assertEqual([path.name for path in copied], ["urok-1.png"])
        self.assertNotIn(b"secret-key", (data_dir() / "backups" / made["name"].replace(".sqlite", ".manifest.json")).read_bytes())
        self.assertEqual(restore_backup("../provider.key")["status"], "failed")

    def _learn_method(self):
        from uchenik.kb.articles import refresh
        from uchenik.store import add_document
        db = connect()
        try:
            add_document(db, "method.md", "Обезличенный учебный метод",
                         "Метод: выбор режима охлаждения.\n"
                         "1. Измерить начальную температуру.\n"
                         "2. Сравнить её с порогом из условия.\n"
                         "3. Выбрать разрешённый режим.\n"
                         "Критерий: результат содержит измерение и выбранный режим.")
            db.commit()
            refresh(db)
            row = db.execute("SELECT * FROM kb_competencies").fetchone()
            self.assertIsNotNone(row)
            return dict(row)
        finally:
            db.close()

    def test_skill_draft_survives_backup_and_is_usable_without_regeneration(self):
        from uchenik.kb.qualify import _skill_text
        skill = self._learn_method()
        root = data_dir() / "skills" / skill["skill_slug"]
        expected = {name: (root / name).read_bytes() for name in ("SKILL.md", "manifest.json")}
        (root / "provider.key").write_text("never-copy-this", encoding="utf-8")
        orphan = data_dir() / "skills" / "unregistered"
        orphan.mkdir()
        (orphan / "SKILL.md").write_text("not-in-database", encoding="utf-8")
        made = create_backup()
        self.assertEqual(made["status"], "completed", made)
        self.assertEqual(made["skill_files"], 2)
        restored = restore_backup(made["name"])
        self.assertEqual(restored["status"], "completed", restored)
        restored_home = data_dir() / "instances" / restored["instance_id"]
        for name, value in expected.items():
            self.assertEqual((restored_home / "skills" / skill["skill_slug"] / name).read_bytes(), value)
        self.assertFalse((restored_home / "skills" / skill["skill_slug"] / "provider.key").exists())
        self.assertFalse((restored_home / "skills" / "unregistered").exists())
        with patch.dict(os.environ, UCHENIK_HOME=str(restored_home)):
            self.assertEqual(_skill_text(skill["skill_slug"]), expected["SKILL.md"].decode().replace("\r\n", "\n"))
            db = connect()
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM kb_competencies").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT public_id FROM kb_competencies").fetchone()[0], skill["public_id"])
            finally:
                db.close()

    def test_export_import_keeps_exact_skill_and_manifest(self):
        from uchenik.backup import export_instance, import_instance
        skill = self._learn_method()
        root = data_dir() / "skills" / skill["skill_slug"]
        expected = {name: (root / name).read_bytes() for name in ("SKILL.md", "manifest.json")}
        archive = data_dir() / "move.zip"
        exported = export_instance(archive)
        self.assertEqual(exported["status"], "completed", exported)
        with zipfile.ZipFile(archive) as packed:
            self.assertEqual({x for x in packed.namelist() if x.startswith("skills/")},
                             {f"skills/{skill['skill_slug']}/{name}" for name in expected})
        target = data_dir() / "portable"
        imported = import_instance(archive, target)
        self.assertEqual(imported["status"], "completed", imported)
        self.assertEqual(imported["skill_files"], 2)
        for name, value in expected.items():
            self.assertEqual((target / "skills" / skill["skill_slug"] / name).read_bytes(), value)

    def test_missing_or_changed_skill_refuses_incomplete_backup(self):
        skill = self._learn_method()
        path = data_dir() / "skills" / skill["skill_slug"] / "SKILL.md"
        path.write_text("changed-after-learning", encoding="utf-8")
        self.assertEqual(create_backup()["status"], "failed")
        path.unlink()
        self.assertEqual(create_backup()["status"], "failed")
        self.assertEqual(list_backups()["backups"], [])

    def test_snapshot_not_live_database_selects_skill_files(self):
        skill = self._learn_method()
        from uchenik import backup
        original = backup._online_backup
        def change_after_snapshot(source, target):
            original(source, target)
            db = connect()
            try:
                db.execute("UPDATE kb_competencies SET skill_slug='not-in-snapshot'")
                db.commit()
            finally:
                db.close()
        with patch.object(backup, "_online_backup", side_effect=change_after_snapshot):
            made = create_backup()
        self.assertEqual(made["status"], "completed", made)
        self.assertEqual(made["skill_files"], 2)
        folder = data_dir() / "backups"
        manifest = json.loads((folder / made["name"].replace(".sqlite", ".manifest.json")).read_text(encoding="utf-8"))
        self.assertIn(f"skills/{skill['skill_slug']}/SKILL.md", {x["name"] for x in manifest["files"]})

    def test_archive_cannot_hide_missing_draft_or_forge_its_database_hash(self):
        from uchenik.backup import export_instance, import_instance
        skill = self._learn_method()
        archive = data_dir() / "move.zip"
        self.assertEqual(export_instance(archive)["status"], "completed")
        with zipfile.ZipFile(archive) as packed:
            members = {name: packed.read(name) for name in packed.namelist()}
        relative = f"skills/{skill['skill_slug']}/SKILL.md"
        self.assertIn(relative, set(members))
        for attack in ("omit", "forge", "escape"):
            with self.subTest(attack=attack):
                changed = dict(members)
                manifest = json.loads(changed["manifest.json"])
                if attack == "omit":
                    del changed[relative]
                    manifest["files"] = [x for x in manifest["files"] if x["name"] != relative]
                elif attack == "forge":
                    changed[relative] = b"forged-draft"
                    for item in manifest["files"]:
                        if item["name"] == relative:
                            item["sha256"] = hashlib.sha256(changed[relative]).hexdigest()
                else:
                    changed["skills/../escape/SKILL.md"] = b"escape"
                    manifest["files"].append({"name": "skills/../escape/SKILL.md", "sha256": hashlib.sha256(b"escape").hexdigest()})
                changed["manifest.json"] = json.dumps(manifest).encode()
                altered = data_dir() / (attack + ".zip")
                with zipfile.ZipFile(altered, "x") as packed:
                    for name, body in changed.items():
                        packed.writestr(name, body)
                target = data_dir() / ("import-" + attack)
                self.assertEqual(import_instance(altered, target)["status"], "failed")
                self.assertFalse(target.exists())

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_skill_directory_junction_refused(self):
        skill = self._learn_method()
        root = data_dir() / "skills" / skill["skill_slug"]
        outside = data_dir() / "outside-skill"
        root.rename(outside)
        linked = subprocess.run([os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "mklink", "/J", str(root), str(outside)],
                                capture_output=True, check=False)
        if linked.returncode:
            self.skipTest("Система не разрешила создать тестовую junction.")
        try:
            self.assertEqual(create_backup()["status"], "failed")
            self.assertTrue((outside / "SKILL.md").is_file())
        finally:
            root.rmdir()

    def test_unsupported_manifest_version_refused(self):
        self._learn_method()
        made = create_backup()
        path = data_dir() / "backups" / made["name"].replace(".sqlite", ".manifest.json")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        for value in ("2", True, 999):
            manifest["schema_version"] = value
            path.write_text(json.dumps(manifest), encoding="utf-8")
            self.assertEqual(restore_backup(made["name"])["status"], "failed")

    def test_select_restored_data_changes_only_next_process_and_can_return(self):
        from uchenik.paths import root_dir, _selected_home
        from uchenik.backup import select_instance
        skill = self._learn_method()
        root = root_dir()
        made = create_backup()
        restored = restore_backup(made['name'])
        selected = restored['instance_id']
        self.assertEqual(select_instance(selected, False)['status'], 'blocked')
        self.assertFalse((root/'active-instance.json').exists())
        self.assertEqual(select_instance(selected, True)['status'], 'completed')
        self.assertEqual(data_dir(), root)
        _selected_home.cache_clear()
        self.assertEqual(data_dir(), root/'instances'/selected)
        db = connect()
        try:
            self.assertEqual(db.execute('SELECT public_id FROM kb_competencies').fetchone()[0], skill['public_id'])
        finally:
            db.close()
        self.assertEqual(select_instance('original', True)['status'], 'completed')
        self.assertNotEqual(data_dir(), root)
        _selected_home.cache_clear()
        self.assertEqual(data_dir(), root)
        self.assertTrue((root/'instances'/selected/'uchenik.sqlite').is_file())

    def test_instance_selection_cannot_be_path_or_incomplete_folder(self):
        from uchenik.backup import select_instance
        from uchenik.paths import root_dir, _selected_home
        self._learn_method()
        for value in ('../other', 'C:/Windows', '', None, [], '00000000-0000-0000-0000-000000000000'):
            self.assertEqual(select_instance(value, True)['status'], 'failed')
        root=root_dir()
        (root/'active-instance.json').write_text(json.dumps({'schema_version':1,'instance_id':'../other'}), encoding='utf-8')
        _selected_home.cache_clear()
        self.assertEqual(data_dir(),root)
        self.assertIn('повреждён',list_backups()['selection_warning'])

    def test_original_attachment_roundtrip_exact_and_download_respects_rights(self):
        from uchenik.learn import import_course, material_bytes, list_materials
        from uchenik.coursebook import grant_rights, revoke_rights
        from uchenik.backup import export_instance, import_instance
        from uchenik.kb.errors import KbError
        from uuid import uuid4
        db=connect()
        try:
            rights=grant_rights(db,{'source_scope':{'origin':'https://lesson.example'},'effects':['read','retain'],
                'purpose':'Исходное вложение для проверки переноса','evidence_refs':['operator-example']},str(uuid4()),'human')['data']
            raw=b'\x00\xffOriginal attachment bytes\r\n'
            imported=import_course(db,[{'origin':'https://lesson.example','url':'https://lesson.example/lesson/1','title':'Урок',
                'text':'Текст урока.','materials':[{'name':'Исходник.bin','data':raw,'url':'https://lesson.example/file/1'}]}])
            self.assertEqual(imported['files'],1)
            listed=list_materials(db)
            public_id=listed['files'][0]['id']
            self.assertEqual(material_bytes(db,public_id),('Исходник.bin',raw))
            archive=data_dir()/'portable.zip'
            self.assertEqual(export_instance(archive)['material_files'],1)
            other=data_dir()/'imported'
            self.assertEqual(import_instance(archive,other)['material_files'],1)
            with patch.dict(os.environ, UCHENIK_HOME=str(other)):
                moved=connect()
                try:
                    self.assertEqual(material_bytes(moved,public_id)[1],raw)
                    revoke_rights(moved,rights['id'],{'expected_version':1},str(uuid4()),'human')
                    self.assertEqual(list_materials(moved)['files'],[])
                    with self.assertRaises(KbError) as caught:material_bytes(moved,public_id)
                    self.assertEqual(caught.exception.status,403)
                finally:moved.close()
        finally:db.close()

    def test_registered_attachment_omission_or_change_refuses_backup(self):
        from uchenik.learn import import_directory
        db=connect()
        try:
            incoming=data_dir()/'incoming';incoming.mkdir()
            raw='Исходный UTF-8 текст с переносом.\r\n'.encode()
            (incoming/'урок.txt').write_bytes(raw)
            self.assertEqual(import_directory(db,str(incoming))['saved'],1)
            relative=db.execute('SELECT path FROM material_files').fetchone()[0]
            self.assertEqual((data_dir()/relative).read_bytes(),raw)
            (data_dir()/relative).write_bytes(b'changed')
            self.assertEqual(create_backup()['status'],'failed')
            (data_dir()/relative).unlink()
            self.assertEqual(create_backup()['status'],'failed')
        finally:db.close()

    def test_unregistered_legacy_materials_are_warned_not_silently_claimed(self):
        from uchenik.learn import list_materials
        db=connect()
        try:
            folder=data_dir()/'materials';folder.mkdir()
            (folder/'old-file.pdf').write_bytes(b'not-classified')
            listed=list_materials(db)
            self.assertEqual(listed['unregistered_files'],1)
            self.assertIn('не подтверждён',listed['warning'])
        finally:db.close()

    def test_archive_version_downgrade_cannot_hide_registered_files(self):
        from uchenik.backup import export_instance, import_instance
        from uchenik.learn import import_directory
        self._learn_method()
        db = connect()
        try:
            incoming = data_dir() / 'incoming'
            incoming.mkdir()
            (incoming / 'original.txt').write_bytes(b'Original bytes\r\n')
            import_directory(db, str(incoming))
        finally:
            db.close()
        archive = data_dir() / 'complete.zip'
        self.assertEqual(export_instance(archive)['status'], 'completed')
        with zipfile.ZipFile(archive) as packed:
            members = {name: packed.read(name) for name in packed.namelist()}
        for version in (1, 2, 3):
            for prefix in ('materials/', 'skills/'):
                with self.subTest(version=version, prefix=prefix):
                    changed = {name: body for name, body in members.items() if not name.startswith(prefix)}
                    manifest = json.loads(changed['manifest.json'])
                    manifest['schema_version'] = version
                    manifest['files'] = [item for item in manifest['files'] if not item['name'].startswith(prefix)]
                    changed['manifest.json'] = json.dumps(manifest).encode()
                    altered = data_dir() / (str(version) + '-' + prefix.strip('/') + '.zip')
                    with zipfile.ZipFile(altered, 'x') as packed:
                        for name, body in changed.items():
                            packed.writestr(name, body)
                    target = data_dir() / (altered.stem + '-target')
                    self.assertEqual(import_instance(altered, target)['status'], 'failed')
                    self.assertFalse(target.exists())

    def test_material_archive_cannot_forge_hash_or_inject_extra_attachment(self):
        from uchenik.backup import export_instance, import_instance
        from uchenik.learn import import_directory
        db = connect()
        try:
            incoming = data_dir() / 'fixture'
            incoming.mkdir()
            (incoming / 'lesson.txt').write_bytes(b'Original attachment\r\n')
            import_directory(db, str(incoming))
        finally:
            db.close()
        archive = data_dir() / 'complete-material.zip'
        self.assertEqual(export_instance(archive)['status'], 'completed')
        with zipfile.ZipFile(archive) as packed:
            members = {name: packed.read(name) for name in packed.namelist()}
        relative = next(name for name in members if name.startswith('materials/'))
        for attack in ('forge', 'extra'):
            with self.subTest(attack=attack):
                changed = dict(members)
                manifest = json.loads(changed['manifest.json'])
                if attack == 'forge':
                    changed[relative] = b'Forged attachment'
                    for item in manifest['files']:
                        if item['name'] == relative:
                            item['sha256'] = hashlib.sha256(changed[relative]).hexdigest()
                else:
                    extra = 'materials/' + '0'*16 + '-' + '1'*16 + '-unregistered.txt'
                    changed[extra] = b'Extra attachment'
                    manifest['files'].append({'name':extra, 'sha256':hashlib.sha256(changed[extra]).hexdigest()})
                changed['manifest.json'] = json.dumps(manifest).encode()
                altered = data_dir() / (attack + '-material.zip')
                with zipfile.ZipFile(altered, 'x') as packed:
                    for name, body in changed.items():
                        packed.writestr(name, body)
                target = data_dir() / (attack + '-material-target')
                self.assertEqual(import_instance(altered, target)['status'], 'failed')
                self.assertFalse(target.exists())

    def test_skill_symlink_refused(self):
        skill = self._learn_method()
        path = data_dir() / "skills" / skill["skill_slug"] / "SKILL.md"
        target = data_dir() / "outside.md"
        target.write_bytes(path.read_bytes())
        path.unlink()
        try:
            path.symlink_to(target)
        except OSError:
            self.skipTest("Система не разрешила создать тестовую символическую ссылку.")
        self.assertEqual(create_backup()["status"], "failed")


if __name__ == "__main__":
    unittest.main()
