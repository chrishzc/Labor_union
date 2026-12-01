"""Opt-in real MySQL coverage for Windows maintenance and signed-file withdrawal.

Only a uniquely named container created by this test may be destroyed. Never
uses the workstation .env, an existing container/volume, or a NAS connection.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
from types import SimpleNamespace
from uuid import uuid4

from dotenv import dotenv_values
import pymysql
import pytest

from infrastructure.archive.contract_documents import FileSystemContractDocumentArchive
from infrastructure.db.controlled_file_repository import MySqlControlledFileWorkflowRepository
from infrastructure.mysql.contract_signback_purge_repository import MySqlContractSignbackPurgeRepository
from infrastructure.mysql.service_before_rematch_repository import MySqlServiceBeforeRematchRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from scripts import initialize_nas_schema as fresh
from scripts import migrate_preserved_database_additive_schema as migration
from scripts import nas_database_maintenance as nas
from scripts.compact_fresh_schema import load_compact_plan
from scripts.sql_statements import split_sql

pytestmark = pytest.mark.skipif(os.getenv("NAS_WINDOWS_MAINTENANCE_MYSQL_TEST") != "1", reason="explicit isolated Docker opt-in")


def test_sql_backup_restore_and_current_upgrade_noop_keep_source_accounts_and_neighbour_data(tmp_path, monkeypatch):
    name = "lu-test-nas-maintenance-" + uuid4().hex[:12]
    run_id = os.getenv("NAS_WINDOWS_MAINTENANCE_TEST_RUN_ID", name)
    source_db = "lu_test_nas_source"
    secret = tmp_path / "secrets"
    secret.mkdir()
    root_password, app_password, read_password = [secrets.token_urlsafe(40) for _ in range(3)]
    (secret / "root-password").write_text(root_password, encoding="utf-8")
    (secret / "app-password").write_text(app_password, encoding="utf-8")

    def docker(*args, **kwargs):
        result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120, **kwargs)
        assert result.returncode == 0, "isolated test Docker operation failed: " + args[0]
        return result.stdout.strip()

    created = False
    try:
        docker("run", "--pull", "never", "-d", "--name", name, "--label", "labor-union.nas-maintenance-test=1",
               "--label", "labor-union.nas-maintenance-run=" + run_id,
               "--publish", "127.0.0.1::3306", "--memory", "768m",
               "--mount", f"type=bind,source={secret},target=/run/mysql-secrets,readonly",
               "-e", "MYSQL_ROOT_PASSWORD_FILE=/run/mysql-secrets/root-password", "-e", "MYSQL_ROOT_HOST=%",
               "-e", "MYSQL_PASSWORD_FILE=/run/mysql-secrets/app-password", "-e", "MYSQL_USER=fixture_app",
               "-e", "MYSQL_DATABASE=" + source_db, "mysql:8.0.46", "--innodb-buffer-pool-size=96M", "--skip-log-bin")
        created = True
        port = int(json.loads(docker("inspect", name))[0]["NetworkSettings"]["Ports"]["3306/tcp"][0]["HostPort"])
        base = {"host": "127.0.0.1", "port": port, "user": "root", "password": root_password, "charset": "utf8mb4"}
        for _ in range(90):
            try:
                pymysql.connect(**base, connect_timeout=1).close()
                break
            except pymysql.MySQLError:
                time.sleep(1)
        else:
            pytest.fail("isolated MySQL did not become ready")
        plan = fresh.schema_plan()
        result = fresh.initialize({**base, "database": source_db}, plan, apply=True, receipt_root=tmp_path / "fresh")
        assert result["status"] == "passed"
        connection = pymysql.connect(**base, autocommit=True)
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE `{source_db}`.nas_maintenance_probe(id INT PRIMARY KEY,note VARCHAR(50),payload BLOB) ENGINE=InnoDB")
            cursor.execute(f"INSERT INTO `{source_db}`.nas_maintenance_probe VALUES (1,%s,%s)", ("中文備份測試", b"\x00\xfffixture"))
            cursor.execute("CREATE DATABASE lu_test_neighbour")
            cursor.execute("CREATE TABLE lu_test_neighbour.sentinel(id INT PRIMARY KEY)")
            cursor.execute("INSERT INTO lu_test_neighbour.sentinel VALUES (7)")
            cursor.execute("CREATE USER 'fixture_reader'@'%%' IDENTIFIED BY %s", (read_password,))
            cursor.execute(f"GRANT SELECT,SHOW VIEW,TRIGGER,EVENT ON `{source_db}`.* TO 'fixture_reader'@'%'")
            cursor.execute("GRANT SHOW_ROUTINE ON *.* TO 'fixture_reader'@'%'")
        connection.close()
        runtime = tmp_path / ".env.fixture"
        runtime.write_text(f"DB_HOST=127.0.0.1\nDB_PORT={port}\nDB_DATABASE={source_db}\nDB_USER=fixture_app\nDB_PASSWORD={app_password}\n", encoding="utf-8")
        settings = {"host": "127.0.0.1", "port": port, "database": source_db, "tls": {}, "tls_files": {}, "ssl_mode": "DISABLED",
                    "environment_file": runtime, "backup_root": tmp_path / nas.BACKUP_FOLDER, "runtime": dotenv_values(runtime),
                    "values": {"NAS_BACKUP_USER": "fixture_reader", "NAS_BACKUP_PASSWORD": read_password,
                               "NAS_MAINTENANCE_USER": "root", "NAS_MAINTENANCE_PASSWORD": root_password}}
        monkeypatch.setattr(nas, "private_directory", lambda p: (Path(p).mkdir(parents=True, exist_ok=True) or Path(p)))
        settings["backup_root"].mkdir()
        monkeypatch.setattr(nas, "is_nas_destination", lambda _: True)
        monkeypatch.setattr(nas.ConnectionConfig, "client_prefix", lambda *_: ["docker"])
        def client_command(config, executable, **_):
            return ["docker", "exec", "-i", "-e", "MYSQL_PWD", name, executable, "--protocol=SOCKET", "--user", config.user,
                    "--default-character-set=utf8mb4"]
        monkeypatch.setattr(nas.migration, "_mysql_base", client_command)
        runtime_before = runtime.read_bytes()
        with pymysql.connect(**base, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SHOW DATABASES")
                schemas_before_backup = cursor.fetchall()
            backup = nas.backup(settings)
            with connection.cursor() as cursor:
                cursor.execute("SHOW DATABASES")
                assert cursor.fetchall() == schemas_before_backup
        assert runtime.read_bytes() == runtime_before
        assert backup.suffix == ".zip"
        assert not list(settings["backup_root"].glob("????-??/*.sql"))
        assert not list(settings["backup_root"].glob("????-??/*.sql.gz"))
        assert not (settings["backup_root"] / "_receipts").exists()
        source_before = nas.migration._table_evidence(nas.reader(settings), source_db)
        backup_sha256 = nas.digest(backup)
        monkeypatch.setattr(nas.tempfile, "tempdir", str(tmp_path))
        connection = pymysql.connect(**base, autocommit=True)
        with connection.cursor() as cursor:
            cursor.execute("SHOW DATABASES")
            schemas_before = cursor.fetchall()
            for _ in range(2):
                cursor.execute(f"UPDATE `{source_db}`.nas_maintenance_probe SET note='changed before replacement' WHERE id=1")
                assert nas.restore(settings, backup) is None
                assert dotenv_values(runtime)["DB_DATABASE"] == source_db
                assert runtime.read_bytes() == runtime_before
                assert nas.digest(backup) == backup_sha256
                assert not list(tmp_path.glob("lu-restore-*"))
                assert not (settings["backup_root"] / "_maintenance").exists()
                assert not list(tmp_path.rglob("same-name-restore.json"))
                assert list(settings["backup_root"].rglob("*.zip")) == [backup]
                assert nas.migration._table_evidence(nas.reader(settings), source_db) == source_before
                cursor.execute("SHOW DATABASES")
                assert cursor.fetchall() == schemas_before
                cursor.execute("SELECT id FROM lu_test_neighbour.sentinel")
                assert cursor.fetchall() == ((7,),)
                for user in ("fixture_app", "fixture_reader"):
                    cursor.execute("SHOW GRANTS FOR %s@'%%'", (user,))
                    assert not any("restore" in row[0] for row in cursor.fetchall())
        connection.close()
        upgrade_run = nas.upgrade(settings)
        assert upgrade_run is None
        assert not (settings["backup_root"] / "_maintenance" / "direct_upgrade").exists()
        assert runtime.read_bytes() == runtime_before
        assert list(settings["backup_root"].glob("????-??/*.zip")) == [backup]
        for user, password in (("fixture_app", app_password), ("fixture_reader", read_password)):
            probe = pymysql.connect(host="127.0.0.1", port=port, user=user, password=password, database=source_db)
            with probe.cursor() as cursor:
                cursor.execute("SELECT note,payload FROM nas_maintenance_probe WHERE id=1")
                assert cursor.fetchone() == ("中文備份測試", b"\x00\xfffixture")
            probe.close()
        connection = pymysql.connect(**base, autocommit=True)
        with connection.cursor() as cursor:
            cursor.execute("SHOW DATABASES")
            assert not any(row[0].startswith("lu_nas_upgrade_") for row in cursor.fetchall())
            cursor.execute("SELECT id FROM lu_test_neighbour.sentinel")
            assert cursor.fetchall() == ((7,),)
        connection.close()
    finally:
        if created:
            info = json.loads(docker("inspect", name))[0]
            assert info["Config"]["Labels"].get("labor-union.nas-maintenance-test") == "1"
            assert info["Config"]["Labels"].get("labor-union.nas-maintenance-run") == run_id
            docker("rm", "-f", "-v", name)


def test_1090_accepts_only_original_signback_sources_on_1089(tmp_path):
    """Apply 1090 to exact 1089 and exercise the scoped signback write and worker."""
    name = "lu-test-signback-1090-" + uuid4().hex[:12]
    database = "lu_test_signback_1090"
    password = secrets.token_urlsafe(40)
    password_file = tmp_path / "root-password"
    password_file.write_text(password, encoding="utf-8")

    def docker(*args):
        result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, f"isolated Docker operation failed: {args[0]}"
        return result.stdout.strip()

    container_id = docker(
        "run", "--pull", "never", "-d", "--name", name, "--publish", "127.0.0.1::3306",
        "--label", f"labor-union.signback-1090-test={name}", "--memory", "768m",
        "--mount", f"type=bind,source={password_file},target=/run/fixture-root-password,readonly",
        "-e", "MYSQL_ROOT_PASSWORD_FILE=/run/fixture-root-password", "-e", "MYSQL_ROOT_HOST=%",
        "-e", f"MYSQL_DATABASE={database}", "mysql:8.0.46", "--innodb-buffer-pool-size=96M", "--skip-log-bin",
    )
    try:
        info = json.loads(docker("inspect", container_id))[0]
        port = int(info["NetworkSettings"]["Ports"]["3306/tcp"][0]["HostPort"])
        config = migration.DatabaseConfig("127.0.0.1", port, "root", password)
        for _ in range(90):
            try:
                connection = config.connect(database, timeout_seconds=2)
                break
            except pymysql.OperationalError:
                time.sleep(1)
        else:
            pytest.fail("isolated MySQL did not become ready")

        artifact = migration._CONTRACT_SIGNBACK_EXISTING_SOURCES_ARTIFACT
        parts = migration.ROOT / "db/schema_parts"
        statements = split_sql((parts / artifact).read_text(encoding="utf-8"))
        prior, successor = migration._contract_signback_trigger_contracts(artifact)
        with connection, connection.cursor() as cursor:
            _install_1089_predecessor(cursor, parts, prior, successor)
            before = migration._owned_classification(migration._schema_snapshot(config, database))
            assert before[migration._CONTRACT_SIGNBACK_REMATCH_ARTIFACT] == "exact"
            assert before[artifact] == "absent"

            case, other_case = "115000901", "115000902"
            plan = _seed_signback_case(cursor, case)
            other_plan = _seed_signback_case(cursor, other_case)
            legacy = _seed_legacy_return(cursor, case, plan)
            other_legacy = _seed_legacy_return(cursor, other_case, other_plan)
            final = _seed_final_document(cursor, case, plan)
            expected_rows = _signback_source_rows(cursor)
            for ordinal, statement in enumerate(statements, 1):
                try:
                    cursor.execute(statement)
                except pymysql.MySQLError as error:
                    pytest.fail(f"1090 statement {ordinal} failed: {error}")
            assert _signback_source_rows(cursor) == expected_rows

            after = migration._owned_classification(migration._schema_snapshot(config, database))
            assert after[migration._CONTRACT_SIGNBACK_REMATCH_ARTIFACT] == "exact"
            assert after[migration._REGISTRY_CASE_DELETION_SIGNING_ARTIFACT] == "exact"
            assert after[artifact] == "exact"
            assert migration._candidate_schema_is_exact(after), {
                name: state for name, state in after.items()
                if not migration._candidate_schema_is_exact({name: state})
            }

            _assert_original_signback_scope(connection, cursor, case, legacy, other_legacy, final, tmp_path)
    finally:
        labels = json.loads(docker("inspect", container_id))[0]["Config"]["Labels"]
        assert labels.get("labor-union.signback-1090-test") == name
        docker("rm", "-f", "-v", container_id)


def _install_1089_predecessor(cursor, parts, prior, successor):
    trigger = re.compile(r"^CREATE TRIGGER\s+`?([\w]+)`?\s", re.I)
    predecessors = {}
    for name in ("166_contract_signing_workflow.sql", "1080_registry_case_deletion_signing_guards.sql"):
        for statement in split_sql((parts / name).read_text(encoding="utf-8")):
            match = trigger.match(statement)
            if match and match[1] in prior:
                predecessors[match[1]] = statement
    assert set(predecessors) == set(prior)
    for step in load_compact_plan()["steps"]:
        statement = step["sql"]
        if statement.startswith("CREATE TABLE `contract_signback_purge_extra_files`"):
            continue
        match = trigger.match(statement)
        if match and match[1] in successor:
            statement = predecessors.get(match[1])
            if statement is None:
                continue
        cursor.execute(statement)


_FIXTURE_SHA = "a" * 64
_LEGACY_WORKBOOK = b"fixture workbook"
_LEGACY_SHA = hashlib.sha256(_LEGACY_WORKBOOK).hexdigest()


def _seed_signback_case(cursor, case):
    cursor.execute("INSERT INTO clients(case_no,name) VALUES (%s,'Synthetic signback')", (case,))
    cursor.execute("INSERT INTO orders(case_no,client_id,status) VALUES (%s,%s,'訂單成立')", (case, cursor.lastrowid))
    cursor.execute(
        "INSERT INTO caregiver_matching_plans(case_no,status,is_active,start_date,end_date,created_by) "
        "VALUES (%s,'accepted',1,'2030-01-01','2030-01-10','fixture')", (case,),
    )
    return cursor.lastrowid


def _seed_legacy_return(cursor, case, plan):
    def asset(key):
        cursor.execute(
            "INSERT INTO media_assets(category,owner_type,owner_id,storage_provider,storage_key,mime_type,file_size,sha256) "
            "VALUES ('contract','contract_signing',%s,'local',%s,"
            "'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',%s,%s)",
            (case, key, len(_LEGACY_WORKBOOK), _LEGACY_SHA),
        )
        return cursor.lastrowid

    template = asset(f"{case}/client/template.xlsx")
    cursor.execute(
        "INSERT INTO contract_document_versions "
        "(case_no,document_scope,document_role,matching_plan_id,document_target_key,template_key,template_sha256,"
        "mapping_sha256,facts_snapshot_sha256,media_asset_id,version_number,created_by) "
        "VALUES (%s,'client_contract','template_generated',%s,'client','fixture',%s,%s,%s,%s,1,'fixture')",
        (case, plan, _FIXTURE_SHA, _FIXTURE_SHA, _FIXTURE_SHA, template),
    )
    template_id = cursor.lastrowid
    receipt_key = f"legacy-{case}"
    storage_key = f"{case}/client/{receipt_key}-signed.xlsx"
    asset_id = asset(storage_key)
    cursor.execute(
        "INSERT INTO contract_document_versions "
        "(case_no,document_scope,document_role,matching_plan_id,document_target_key,source_document_version_id,"
        "media_asset_id,version_number,created_by) VALUES (%s,'client_contract','signed_return',%s,'client',%s,%s,2,'fixture')",
        (case, plan, template_id, asset_id),
    )
    doc_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO contract_signing_events "
        "(case_no,document_version_id,matching_plan_id,event_type,event_key,actor,payload) "
        "VALUES (%s,%s,%s,'signed_received',%s,'fixture',JSON_OBJECT())", (case, doc_id, plan, receipt_key),
    )
    cursor.execute(
        "INSERT INTO contract_signing_command_receipts "
        "(idempotency_key,command_fingerprint,command_kind,case_no,document_version_id,signing_event_id,correlation_id,result_snapshot) "
        "VALUES (%s,%s,'record_client_signed_return',%s,%s,%s,'fixture',JSON_OBJECT())",
        (receipt_key, _FIXTURE_SHA, case, doc_id, cursor.lastrowid),
    )
    return ("legacy_return", doc_id, asset_id, f"legacy:{doc_id}", storage_key, storage_key,
            None, None, len(_LEGACY_WORKBOOK), _LEGACY_SHA, json.dumps([receipt_key]))


def _seed_final_document(cursor, case, plan):
    session = "ces_" + "1" * 32
    cursor.execute(
        "INSERT INTO precontract_service_commitments(case_no,matching_plan_id,commitment_key,plan_snapshot_sha256,created_by) "
        "VALUES (%s,%s,'fixture-commitment',%s,'fixture')", (case, plan, _FIXTURE_SHA),
    )
    commitment_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO line_delivery_tasks "
        "(recipient_type,recipient_identity,message_kind,payload_snapshot,payload_fingerprint,scheduled_at_utc,"
        "source_aggregate_type,source_aggregate_identity,idempotency_key,correlation_id) "
        "VALUES ('user','fixture','text',JSON_OBJECT(),%s,UTC_TIMESTAMP(6),'contract_signing',%s,'fixture-task','fixture')",
        (_FIXTURE_SHA, case),
    )
    task_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO contract_external_signing_sessions "
        "(external_signing_session_id,case_no,matching_plan_id,current_document_set_sha256,"
        "commitment_id,client_reminder_task_id,session_state,aggregate_version,activated_by_actor) "
        "VALUES (%s,%s,%s,%s,%s,%s,'completed',1,'fixture')",
        (session, case, plan, _FIXTURE_SHA, commitment_id, task_id),
    )
    session_id = cursor.lastrowid
    staging_id, file_id = "cfs_" + "2" * 32, "cf_" + "3" * 32
    key = "final-signed-contract"
    cursor.execute(
        "INSERT INTO controlled_file_staging_objects "
        "(staging_id,storage_locator,owner_type,subject_reference,object_key,purpose,logical_folder,original_filename,"
        "content_type,size_bytes,content_sha256,staging_state,idempotency_key,command_fingerprint,created_by_actor,expires_at_utc,applied_at_utc) "
        "VALUES (%s,'staging/final','contract_signing',%s,%s,'final_signed_contract','case','final.pdf',"
        "'application/pdf',16,%s,'applied','staging-fixture',%s,'fixture','2099-01-01',UTC_TIMESTAMP(6))",
        (staging_id, case, key, _FIXTURE_SHA, _FIXTURE_SHA),
    )
    cursor.execute(
        "INSERT INTO controlled_file_objects "
        "(opaque_object_id,source_staging_id,owner_type,subject_reference,object_key,purpose,logical_folder,filename,"
        "storage_locator,content_type,size_bytes,content_sha256,version_number,created_by_actor) "
        "VALUES (%s,%s,'contract_signing',%s,%s,'final_signed_contract','case','final.pdf','objects/final',"
        "'application/pdf',16,%s,1,'fixture')", (file_id, cursor.lastrowid, case, key, _FIXTURE_SHA),
    )
    object_id = cursor.lastrowid
    document_id = "cfd_" + "4" * 32
    cursor.execute(
        "INSERT INTO contract_final_document_versions "
        "(final_document_id,external_signing_session_id,case_no,source_document_set_sha256,controlled_file_object_id,"
        "version_number,contract_identity,content_type,size_bytes,content_sha256,created_by_actor) "
        "VALUES (%s,%s,%s,%s,%s,1,'fixture','application/pdf',16,%s,'fixture')",
        (document_id, session_id, case, _FIXTURE_SHA, object_id, _FIXTURE_SHA),
    )
    version_id = cursor.lastrowid
    receipt_id = "cesr_" + "5" * 32
    receipt_snapshot = {
        "receipt_id": receipt_id,
        "session_id": session,
        "contract_identity": "fixture",
        "document": {
            "case_no": case, "final_document_id": document_id, "file_id": file_id,
            "version": 1, "filename": "final.pdf", "mime_type": "application/pdf", "size_bytes": 16,
        },
    }
    cursor.execute(
        "INSERT INTO contract_external_signing_receipts "
        "(receipt_id,external_signing_session_id,command_type,schema_version,idempotency_key,command_fingerprint,"
        "preview_fingerprint,expected_status_version,result_status_version,final_document_version_id,result_snapshot,"
        "outcome_state,actor_ref,correlation_id,applied_at_utc) "
        "VALUES (%s,%s,'apply_final_signed_contract','contract-external-signing-receipt.v1','fixture-final',%s,%s,"
        "0,1,%s,%s,'completed','fixture','fixture',UTC_TIMESTAMP(6))",
        (receipt_id, session_id, _FIXTURE_SHA, _FIXTURE_SHA, version_id, json.dumps(receipt_snapshot)),
    )
    return ("final_document", version_id, object_id, file_id, key, "objects/final", staging_id,
            "staging/final", 16, _FIXTURE_SHA, "[]")


def _signback_source_rows(cursor):
    rows = {}
    for table in ("contract_document_versions", "contract_signing_command_receipts", "contract_final_document_versions",
                  "contract_external_signing_receipts", "media_assets", "controlled_file_objects"):
        cursor.execute(f"SELECT * FROM {table} ORDER BY id")
        rows[table] = cursor.fetchall()
    return rows


def _assert_original_signback_scope(connection, cursor, case, legacy, other_legacy, final, tmp_path):
    writer = MySqlContractSignbackPurgeRepository(connection)
    files = MySqlControlledFileWorkflowRepository(connection)
    assert files.get_readback(final[3]) is not None
    before_preview = _signback_source_rows(cursor)
    preview = writer.preview(case)
    assert preview.signed_count == 2
    assert _signback_source_rows(cursor) == before_preview
    archive_root = tmp_path / "contract-archive"
    original_file = archive_root / legacy[4]
    other_file = archive_root / other_legacy[4]
    for path in (original_file, other_file):
        path.parent.mkdir(parents=True)
        path.write_bytes(_LEGACY_WORKBOOK)

    with MySqlUnitOfWork(connection) as transaction:
        event_id = _insert_rematch_event(cursor, case)
        _assert_signback_guards(cursor, case, event_id, legacy, other_legacy, final)
        assert writer.purge_for_rematch(case, event_id, expected=preview).signed_count == 2
        transaction.commit()

    assert writer.preview(case).signed_count == 0
    assert files.get_readback(final[3]) is None
    cursor.execute("SELECT id FROM contract_document_versions WHERE id=%s", (other_legacy[1],))
    assert cursor.fetchone()["id"] == other_legacy[1]
    cursor.execute("SELECT id FROM contract_external_signing_receipts WHERE final_document_version_id=%s", (final[1],))
    assert cursor.fetchone() is None

    worker = MySqlServiceBeforeRematchRepository(connection)
    assert event_id in worker.pending_signback_cleanups()
    controlled_deletions = []
    controlled = SimpleNamespace(purge_committed_signback=lambda **proof: controlled_deletions.append(proof))
    assert worker.cleanup_signbacks(event_id, controlled, legacy_archive=FileSystemContractDocumentArchive(archive_root)) == 2
    assert event_id not in worker.pending_signback_cleanups()
    assert controlled_deletions == [{
        "staging_id": final[6], "storage_locator": final[5], "expected_size": final[8], "expected_sha256": final[9],
    }]
    assert not original_file.exists()
    assert other_file.read_bytes() == _LEGACY_WORKBOOK
    cursor.execute("SELECT id FROM media_assets WHERE id IN (%s,%s)", (legacy[2], other_legacy[2]))
    assert cursor.fetchall() == [{"id": other_legacy[2]}]


def _insert_rematch_event(cursor, case):
    cursor.execute(
        "INSERT INTO order_lifecycle_state_events "
        "(case_no,trigger_event,before_status,after_status,actor,business_date,expected_version,idempotency_key,facts_snapshot) "
        "SELECT case_no,'service_before_rematch_started',status,status,'fixture','2030-01-01',"
        "lifecycle_version,'fixture-rematch',JSON_OBJECT() FROM orders WHERE case_no=%s", (case,),
    )
    return cursor.lastrowid


def _assert_signback_guards(cursor, case, event_id, legacy, other_legacy, final):
    cursor.execute("SAVEPOINT before_guard_probe")
    cursor.execute(
        "INSERT INTO contract_signback_purge_operations(rematch_event_id,case_no,connection_id,file_count) "
        "VALUES (%s,%s,CONNECTION_ID(),0)", (event_id, case),
    )
    queue = (
        "INSERT INTO contract_signback_purge_extra_files "
        "(rematch_event_id,source_kind,source_document_id,storage_object_id,file_id,object_key,storage_locator,"
        "staging_id,staging_locator,size_bytes,content_sha256,legacy_receipt_keys) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
    )
    with pytest.raises(pymysql.MySQLError, match="file must match an original signback source"):
        cursor.execute(queue, (event_id, *other_legacy))
    cursor.execute(queue, (event_id, *legacy))
    cursor.execute(queue, (event_id, *final))
    with pytest.raises(pymysql.MySQLError, match="contract_final_document_versions records cannot be deleted"):
        cursor.execute("DELETE FROM contract_final_document_versions WHERE id=%s", (final[1],))
    cursor.execute("SET @contract_signback_purge_event=%s", (event_id,))
    seal = "UPDATE contract_signback_purge_operations SET sealed_at_utc=UTC_TIMESTAMP(6) WHERE rematch_event_id=%s"
    with pytest.raises(pymysql.MySQLError, match="original signback rows must be withdrawn before sealing"):
        cursor.execute(seal, (event_id,))
    cursor.execute("SET @contract_signback_purge_event=NULL")
    cursor.execute("ROLLBACK TO SAVEPOINT before_guard_probe")
    cursor.execute("RELEASE SAVEPOINT before_guard_probe")
