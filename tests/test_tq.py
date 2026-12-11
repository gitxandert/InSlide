import csv
import io
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openpyxl import Workbook, load_workbook

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_DIR))

import app as app_module
import renaming


class FakeProcess:
    def __init__(self, output=b"", return_code=0):
        self.stdout = io.BytesIO(output)
        self.return_code = return_code

    def wait(self):
        return self.return_code

    def poll(self):
        return self.return_code


def write_csv(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def mapping_row(original_path, pid, section):
    row = {
        "AccessionID": "NP25-100",
        "Organ": "BRAIN",
        "PID": pid,
        "AccessionDate": "20250101",
        "Timepoint": "XXXX",
        "Stain": "HE",
        "ImageType": "WSI",
        "SampAcqType": "RE",
        "BlockNumber": "B4",
        "SectionCount": section,
        "OriginalPath": original_path,
        "Approved": "True",
    }
    row["NewName"] = renaming.build_new_name(row)
    return row


class TQTransferTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.batch_base = self.root / "batches"
        self.batch = self.batch_base / "SS12797" / "2026-07-20"
        (self.batch / "label").mkdir(parents=True)
        (self.batch / "macro").mkdir()
        write_csv(
            self.batch / "enriched.csv",
            [
                "AccessionID",
                "Stain",
                "BlockNumber",
                "ParsingQCPassed",
                "original_slide_path",
                "label_path",
                "macro_path",
            ],
            [
                {
                    "AccessionID": "NP25-100",
                    "Stain": "HE",
                    "BlockNumber": "B4",
                    "ParsingQCPassed": "TRUE",
                    "original_slide_path": r"D:\scanner\misc\one.svs",
                    "label_path": "label/one.png",
                    "macro_path": "macro/one.png",
                },
                {
                    "AccessionID": "NP25-100",
                    "Stain": "HE",
                    "BlockNumber": "B4",
                    "ParsingQCPassed": "TRUE",
                    "original_slide_path": r"D:\scanner\misc\two.svs",
                    "label_path": "label/two.png",
                    "macro_path": "macro/two.png",
                },
            ],
        )
        (self.batch / "label" / "one.png").write_bytes(b"label image")
        (self.batch / "macro" / "one.png").write_bytes(b"macro image")
        write_csv(
            self.batch / "completed_stages.csv",
            ["QC", "Renamed"],
            [{"QC": "True", "Renamed": "True"}],
        )
        renaming.atomic_write(
            self.batch / "name_mapping.csv",
            renaming.MAPPING_FIELDS,
            [
                mapping_row(
                    r"D:\scanner\misc\one.svs", "AAAAAA", "001"
                ),
                mapping_row(
                    r"D:\scanner\misc\two.svs", "AAAAAA", "002"
                ),
            ],
        )

        self.sdl_path = self.root / "Slide_Digitization_Log.xlsx"
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = app_module.Config.SDL_SHEET_NAME
        worksheet.append(app_module.SDL_HEADERS)
        row = [None] * len(app_module.SDL_HEADERS)
        row[app_module.SDL_HEADERS.index("Accession ID")] = "NP25-100"
        row[app_module.SDL_HEADERS.index("Type")] = "PROSP"
        row[app_module.SDL_HEADERS.index("Scanner")] = "RSCH1 (SS12797)"
        row[app_module.SDL_HEADERS.index("Date Loaded")] = app_module.datetime.date(
            2026, 7, 20
        )
        row[app_module.SDL_HEADERS.index("Pushed to SFTP Server")] = False
        worksheet.append(row)
        workbook.save(self.sdl_path)
        workbook.close()

        self.tq_home = self.root / ".tq"
        self.tq_home.mkdir()
        (self.tq_home / "config.toml").write_text(
            'username = "operator"\nftp_addr = "sftp.example"\nftp_dir = "/transfer"\n',
            encoding="utf-8",
        )
        self.original_config = {
            "INSLIDE_BATCHES": app_module.Config.INSLIDE_BATCHES,
            "INSTANCE_DIR": app_module.Config.INSTANCE_DIR,
            "SDL_FILE_PATH": app_module.Config.SDL_FILE_PATH,
            "TQ_HOME_DIR": app_module.Config.TQ_HOME_DIR,
            "TQ_TRANSFER_LOG_DIR": app_module.Config.TQ_TRANSFER_LOG_DIR,
            "TQ_EXECUTABLE": app_module.Config.TQ_EXECUTABLE,
            "IMAGE_STAGING_ROOT": app_module.Config.IMAGE_STAGING_ROOT,
            "IMAGE_STAGING_HOST_DISPLAY": (
                app_module.Config.IMAGE_STAGING_HOST_DISPLAY
            ),
            "COPATH_CLONE": app_module.Config.COPATH_CLONE,
        }
        app_module.Config.INSLIDE_BATCHES = str(self.batch_base)
        app_module.Config.INSTANCE_DIR = str(self.root / "instance")
        self.old_testing = app_module.app.config["TESTING"]
        app_module.app.config.update(TESTING=True, SECRET_KEY="tq-test")
        app_module.batch_contexts.clear()
        catalog_batches, _ = app_module.discover_batches()
        app_module.batch_catalog.update_stages(
            app_module.Config.INSTANCE_DIR,
            catalog_batches[0].id,
            qc_complete=True,
            renamed_complete=True,
        )
        app_module.Config.SDL_FILE_PATH = str(self.sdl_path)
        app_module.Config.TQ_HOME_DIR = str(self.tq_home)
        app_module.Config.TQ_TRANSFER_LOG_DIR = str(self.batch_base / "transfer_logs")
        app_module.Config.TQ_EXECUTABLE = "tq"
        app_module.Config.IMAGE_STAGING_ROOT = str(self.root / "image_staging")
        app_module.Config.IMAGE_STAGING_HOST_DISPLAY = r"D:\image_staging"
        app_module.Config.COPATH_CLONE = str(self.root / "copath-clone")
        renaming.initialize_clone(Path(app_module.Config.COPATH_CLONE))
        app_module.batch_contexts.clear()
        with app_module._tq_state_lock:
            app_module._tq_drafts.clear()
            app_module._tq_jobs.clear()
            app_module._tq_active_job_id = None

        self.old_users = app_module.user_manager.users.copy()
        self.user = app_module.User("tq-user", "", False)
        self.admin = app_module.User("tq-admin", "", is_admin=True)
        app_module.user_manager.users[self.user.id] = self.user
        app_module.user_manager.users[self.admin.id] = self.admin
        self.client = app_module.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = self.user.id
            session["_fresh"] = True

    def login_as(self, user):
        with self.client.session_transaction() as session:
            session["_user_id"] = user.id
            session["_fresh"] = True

    def tearDown(self):
        for name, value in self.original_config.items():
            setattr(app_module.Config, name, value)
        app_module.batch_contexts.clear()
        with app_module._tq_state_lock:
            app_module._tq_drafts.clear()
            app_module._tq_jobs.clear()
            app_module._tq_active_job_id = None
        app_module.user_manager.users = self.old_users
        app_module.app.config["TESTING"] = self.old_testing
        self.temporary.cleanup()

    def catalog(self):
        slides, warnings = app_module._tq_catalog()
        self.assertEqual([], warnings)
        self.assertEqual(2, len(slides))
        return slides

    def wait_for_accession_catalog(self):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job = self.client.get("/accessions/job").get_json()
            if job["status"] not in {"queued", "catalog_syncing", "sdl_syncing"}:
                self.assertIn(job["status"], {"files_syncing", "complete"}, job)
                return job
            time.sleep(0.02)
        self.fail("Accession catalog sync did not finish")

    def test_accession_editor_updates_catalog_and_exports_current_files(self):
        self.catalog()
        page = self.client.get("/accessions").data
        self.assertIn(b"Find accessions", page)
        self.assertIn(b"Set one field for all loaded accessions", page)
        self.assertIn(b"Preview changes", page)
        self.assertIn(b"Assign next available PID", page)
        self.assertIn(b"request(urls.preview,payload)", page)
        self.assertIn(b"selected.clear();loaded.clear();opened.clear();slideDrafts.clear()", page)
        self.assertIn(b"lastSearchTerm=`${kind}:${term}`", page)
        self.assertIn(b'id="search-kind"', page)
        self.assertIn(b'id="filter-selected"', page)
        self.assertEqual(len(app_module.ACCESSION_EDIT_FIELDS), page.count(b'data-filter-field="'))
        self.assertEqual(1, page.count(b"selected.clear();loaded.clear();opened.clear();slideDrafts.clear()"))
        self.assertIn(b"catalog={accessions:data.accessions,slides:data.slides,versions:data.versions}", page)
        self.assertIn(b'id="toggle-all"', page)
        self.assertIn(b"Unselect all returned", page)
        self.assertIn(b"All matched accessions are selected", page)
        self.assertLess(page.index(b"showSaveFilePicker"),
                        page.index(b"request(urls[kind]"))
        self.assertIn(b"Preparing ${label} CSV", page)
        self.assertNotIn(b"sessionStorage", page)
        self.assertNotIn(b"include_selection=1", page)
        self.assertIn(b"if(!selected.size||saveBusy||exportBusy)return", page)
        self.assertNotIn(b"if(!selected.size||[...selected].some", page)
        self.assertLess(page.index(b"Find accessions"), page.index(b"Returned accessions"))
        self.assertLess(page.index(b"Returned accessions"), page.index(b"Selected slides"))
        batch_id = app_module.batch_catalog.list_batches(app_module.Config.INSTANCE_DIR)[0]["public_id"]
        app_module.batch_catalog.update_stages(app_module.Config.INSTANCE_DIR,
                                                batch_id, renamed_complete=False)
        self.assertEqual(2, len(self.client.get(
            "/accessions/search?q=NP25-100").get_json()["slides"]))
        app_module.batch_catalog.update_stages(app_module.Config.INSTANCE_DIR,
                                                batch_id, renamed_complete=True)
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        self.assertEqual(2, len(search["slides"]))
        key = search["accessions"][0]["accession_key"]
        selection = {"accession_keys": [key]}
        app_module.batch_catalog.set_metadata(app_module.Config.INSTANCE_DIR,
                                              "transfer_signature", "")
        self.assertEqual(200, self.client.post(
            "/accessions/export/metadata", json=selection).status_code)
        app_module._tq_prepare_catalog()
        invalid = self.client.post("/accessions/update", json={
            **selection, "versions": search["versions"],
            "changes": {"PID": "BAD"},
        })
        self.assertEqual(409, invalid.status_code)
        write_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv",
            renaming.IDENTIFIER_FIELDS,
            [{"AccessionID": "NP25-100", "Organ": "BRAIN", "MRN": "", "PID": "AAAAAA"}],
        )
        edit = {
            **selection,
            "versions": search["versions"],
            "changes": {"Organ": "BREAST", "Type": "RETRO"},
        }
        before_state = app_module.batch_catalog.document_state(
            app_module.Config.INSTANCE_DIR, batch_id, "name_mapping")
        preview = self.client.post("/accessions/preview", json=edit)
        self.assertEqual(200, preview.status_code, preview.get_json())
        self.assertEqual(2, preview.get_json()["changed_slides"])
        self.assertEqual("BRAIN", preview.get_json()["slides"][0]["before"]["Organ"])
        self.assertEqual("BREAST", preview.get_json()["slides"][0]["after"]["Organ"])
        self.assertEqual(before_state["desired_version"],
                         app_module.batch_catalog.document_state(
                             app_module.Config.INSTANCE_DIR, batch_id,
                             "name_mapping")["desired_version"])
        workbook = load_workbook(self.sdl_path)
        self.assertEqual("PROSP", workbook.active.cell(
            2, app_module.SDL_HEADERS.index("Type") + 1).value)
        workbook.close()
        with mock.patch.object(app_module.batch_catalog, "claim_export", return_value=None):
            response = self.client.post("/accessions/update", json=edit)
            self.assertEqual(202, response.status_code, response.get_json())
            self.wait_for_accession_catalog()
            sync = self.client.post("/accessions/sync", json=selection).get_json()
            self.assertTrue(sync["ready"])
            self.assertEqual(1, sync["pending_files"])
            organs = self.client.get("/tq/catalog/options").get_json()["options"]["organ"]
            self.assertIn("BREAST", organs)
            self.assertNotIn("BRAIN", organs)
            _, file_rows = renaming.read_csv(self.batch / "name_mapping.csv")
            self.assertEqual("BRAIN", file_rows[0]["Organ"])
            metadata = self.client.post("/accessions/export/metadata", json=selection)
            self.assertEqual(200, metadata.status_code)
            rows = list(csv.DictReader(io.StringIO(metadata.get_data(as_text=True))))
            self.assertEqual(2, len(rows))
            self.assertTrue(all(row["accession_slide_count"] == "2" for row in rows))
            self.assertTrue(all(row["organ"] == "BREAST" and row["pid"] == "AAAAAB"
                                and row["sdl_types"] == "RETRO" for row in rows))
            self.assertIn("one.svs", rows[0]["original_path"])
            self.assertEqual("one.svs", rows[0]["original_filename"])
            self.assertIn("AAAAAB", rows[0]["destination_name"])
            copath = self.client.post("/accessions/export/copath", json=selection)
            self.assertEqual(200, copath.status_code)
            self.assertEqual([], list(csv.DictReader(io.StringIO(copath.get_data(as_text=True)))))
            write_csv(self.batch / "pending_CoPath_data.csv", renaming.COPATH_FIELDS,
                      [{"accession_id": "NP25-100", "report": "Pending report"}])
            copath = self.client.post("/accessions/export/copath", json=selection)
            self.assertEqual("Pending report", list(csv.DictReader(
                io.StringIO(copath.get_data(as_text=True))))[0]["report"])
        app_module._drain_document_exports()
        self.assertEqual("complete", self.client.get("/accessions/job").get_json()["status"])
        _, file_rows = renaming.read_csv(self.batch / "name_mapping.csv")
        self.assertEqual("BREAST", file_rows[0]["Organ"])
        workbook = load_workbook(self.sdl_path)
        self.assertEqual("RETRO", workbook.active.cell(2, app_module.SDL_HEADERS.index("Type") + 1).value)
        workbook.close()

    def test_accession_editor_organ_change_reassigns_pid_without_copath_data(self):
        batch_id = app_module.batch_catalog.list_batches(
            app_module.Config.INSTANCE_DIR
        )[0]["public_id"]
        fields, mapping, _ = app_module._load_batch_document(batch_id, "name_mapping")
        for row in mapping:
            row["Organ"] = "BREAST"
            row["NewName"] = renaming.build_new_name(row)
        app_module._replace_batch_document(batch_id, "name_mapping", fields, mapping)
        write_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv",
            renaming.IDENTIFIER_FIELDS,
            [
                {"AccessionID": "NP25-100", "Organ": "BRAIN", "MRN": "", "PID": "AAAAAA"},
                {"AccessionID": "NP24-1", "Organ": "BREAST", "MRN": "MRN1", "PID": "AAAAAA"},
            ],
        )
        self.catalog()
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        key = search["accessions"][0]["accession_key"]
        edit = {
            "accession_keys": [key],
            "versions": search["versions"],
            "changes": {"Organ": "BREAST"},
        }

        preview = self.client.post("/accessions/preview", json=edit)
        self.assertEqual(200, preview.status_code, preview.get_json())
        self.assertTrue(all(
            row["after"] == {"Organ": "BREAST", "PID": "AAAAAB"}
            for row in preview.get_json()["slides"]
        ))
        self.assertEqual(202, self.client.post("/accessions/update", json=edit).status_code)
        self.wait_for_accession_catalog()

        _, identifiers = renaming.read_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv"
        )
        selected = next(row for row in identifiers if row["AccessionID"] == "NP25-100")
        self.assertEqual("BREAST", selected["Organ"])
        self.assertEqual("", selected["MRN"])
        self.assertEqual("AAAAAB", selected["PID"])
        metadata = self.client.post(
            "/accessions/export/metadata", json={"accession_keys": [key]}
        )
        rows = list(csv.DictReader(io.StringIO(metadata.get_data(as_text=True))))
        self.assertTrue(all(
            row["organ"] == "BREAST" and row["pid"] == "AAAAAB" for row in rows
        ))

    def test_accession_editor_assigns_next_pid_for_current_organ_and_mrn(self):
        self.catalog()
        write_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv",
            renaming.IDENTIFIER_FIELDS,
            [
                {"AccessionID": "NP25-100", "Organ": "BRAIN", "MRN": "MRN1", "PID": "AAAAFJ"},
                {"AccessionID": "NP24-1", "Organ": "BRAIN", "MRN": "MRN2", "PID": "AAABCD"},
            ],
        )
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        key = search["accessions"][0]["accession_key"]
        edit = {"accession_keys": [key], "versions": search["versions"],
                "changes": {}, "assign_next_pid": True}
        preview = self.client.post("/accessions/preview", json=edit)
        self.assertEqual(200, preview.status_code, preview.get_json())
        self.assertEqual({"PID": "AAABCE"}, preview.get_json()["slides"][0]["after"])
        self.assertEqual(202, self.client.post("/accessions/update", json=edit).status_code)
        self.wait_for_accession_catalog()
        _, identifiers = renaming.read_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv"
        )
        self.assertEqual("AAABCE", next(row for row in identifiers
                                       if row["AccessionID"] == "NP25-100")["PID"])
        rows = self.client.post("/accessions/selection", json={"accession_keys": [key]}).get_json()
        self.assertTrue(all(slide["pid"] == "AAABCE" for slide in rows["slides"]))

        write_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv",
            renaming.IDENTIFIER_FIELDS,
            [*identifiers, {"AccessionID": "NP25-101", "Organ": "BRAIN",
                            "MRN": "MRN1", "PID": "AAABCE"}],
        )
        rejected = self.client.post("/accessions/preview", json={**edit, "versions": rows["versions"]})
        self.assertEqual(409, rejected.status_code)
        self.assertIn("share this organ and MRN", rejected.get_json()["error"])

    def test_accession_editor_assigns_next_pid_without_mrn(self):
        self.catalog()
        write_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv",
            renaming.IDENTIFIER_FIELDS,
            [
                {"AccessionID": "NP25-100", "Organ": "BRAIN", "MRN": "", "PID": "AAAAFJ"},
                {"AccessionID": "NP24-1", "Organ": "BRAIN", "MRN": "", "PID": "AAABCD"},
            ],
        )
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        key = search["accessions"][0]["accession_key"]
        edit = {"accession_keys": [key], "versions": search["versions"],
                "changes": {}, "assign_next_pid": True}
        preview = self.client.post("/accessions/preview", json=edit)
        self.assertEqual(200, preview.status_code, preview.get_json())
        self.assertEqual("AAABCE", preview.get_json()["slides"][0]["after"]["PID"])
        self.assertEqual(202, self.client.post("/accessions/update", json=edit).status_code)
        self.wait_for_accession_catalog()
        _, identifiers = renaming.read_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv"
        )
        self.assertEqual("AAABCE", next(row for row in identifiers
                                       if row["AccessionID"] == "NP25-100")["PID"])
        self.assertEqual("AAABCD", next(row for row in identifiers
                                       if row["AccessionID"] == "NP24-1")["PID"])
        selected = self.client.post("/accessions/selection", json={"accession_keys": [key]}).get_json()
        self.assertTrue(all(slide["pid"] == "AAABCE" for slide in selected["slides"]))

    def test_accession_editor_imports_txt_and_selected_csv_column(self):
        self.catalog()
        txt = self.client.post("/accessions/file", json={
            "name": "list.txt", "text": "NP25-100\r\nMISSING\r\nnp25-100\n",
        })
        self.assertEqual(200, txt.status_code)
        self.assertEqual(2, txt.get_json()["requested"])
        self.assertEqual(1, txt.get_json()["found"])
        self.assertEqual(["MISSING"], txt.get_json()["missing"])
        self.assertEqual(2, len(txt.get_json()["slides"]))
        large_txt = self.client.post("/accessions/file", json={
            "name": "large.txt", "text": "NP25-100\n" + "\n" * 2_100_000,
        })
        self.assertEqual(200, large_txt.status_code)
        self.assertEqual(1, large_txt.get_json()["found"])

        csv_text = 'Comment,Accession,Other\n"contains, comma",NP25-100,x\nno match,MISSING,y\n'
        preview = self.client.post("/accessions/file", json={
            "name": "list.csv", "text": csv_text,
        })
        self.assertEqual(["Comment", "Accession", "Other"], preview.get_json()["columns"])
        imported = self.client.post("/accessions/file", json={
            "name": "list.csv", "text": csv_text, "column": 1,
        })
        self.assertEqual(200, imported.status_code)
        self.assertEqual(1, imported.get_json()["found"])
        self.assertEqual(400, self.client.post("/accessions/file", json={
            "name": "bad.csv", "text": 'ID\n"unterminated', "column": 0,
        }).status_code)

    def test_accession_editor_searches_mrn_individually_and_from_file(self):
        self.catalog()
        with app_module.batch_catalog.connection(app_module.Config.INSTANCE_DIR) as connection:
            connection.execute(
                "UPDATE transfer_slides SET accession=?, accession_key=? WHERE source_row=1",
                ("NP25-101", "np25-101"),
            )
        write_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv",
            renaming.IDENTIFIER_FIELDS,
            [
                {"AccessionID": "NP25-100", "Organ": "BRAIN", "MRN": "MRN1", "PID": "AAAAAA"},
                {"AccessionID": "NP25-101", "Organ": "BRAIN", "MRN": "MRN1", "PID": "AAAAAA"},
                {"AccessionID": "NP25-102", "Organ": "BRAIN", "MRN": "", "PID": "AAAAAC"},
            ],
        )
        search = self.client.post("/accessions/search", json={"kind": "mrn", "q": "mrn1"})
        self.assertEqual(200, search.status_code, search.get_json())
        self.assertEqual(["np25-100", "np25-101"],
                         [row["accession_key"] for row in search.get_json()["accessions"]])
        self.assertEqual([], self.client.post("/accessions/search", json={
            "kind": "mrn", "q": "MRN"
        }).get_json()["accessions"])
        self.assertEqual([], self.client.post("/accessions/search", json={
            "kind": "mrn", "q": "MRN1", "offset": 2
        }).get_json()["accessions"])
        imported = self.client.post("/accessions/file", json={
            "name": "mrns.txt", "text": "MRN1\nMISSING\nmrn1\n", "kind": "mrn",
        }).get_json()
        self.assertEqual((2, 1, 2),
                         (imported["requested"], imported["matched_values"], imported["found"]))
        self.assertEqual(["MISSING"], imported["missing"])
        csv_import = self.client.post("/accessions/file", json={
            "name": "mrns.csv", "text": "Other,MRN\nx,MRN1\ny,MISSING\n",
            "column": 1, "kind": "mrn",
        }).get_json()
        self.assertEqual(2, csv_import["found"])
        self.assertEqual(["MISSING"], csv_import["missing"])
        write_csv(
            Path(app_module.Config.COPATH_CLONE) / "all_iuh_identifiers.csv",
            renaming.IDENTIFIER_FIELDS,
            [{"AccessionID": "NP25-100", "Organ": "BRAIN", "MRN": "MRN1", "PID": "AAAAAA"},
             {"AccessionID": "NP25-101", "Organ": "BRAIN", "MRN": "", "PID": "AAAAAB"}],
        )
        self.assertEqual(["np25-100"], [row["accession_key"] for row in
                         self.client.post("/accessions/search", json={
                             "kind": "mrn", "q": "MRN1"
                         }).get_json()["accessions"]])

    def test_accession_search_refreshes_stale_transfer_catalog_after_miss(self):
        self.catalog()
        with app_module.batch_catalog.connection(app_module.Config.INSTANCE_DIR) as connection:
            connection.execute("DELETE FROM transfer_slides")
            connection.execute(
                "UPDATE catalog_metadata SET value='' WHERE key='transfer_signature'"
            )

        search = self.client.get("/accessions/search?q=NP25-100").get_json()

        self.assertEqual(["np25-100"], [row["accession_key"] for row in search["accessions"]])
        self.assertEqual(2, len(search["slides"]))

    def test_accession_search_matches_only_exact_key(self):
        self.catalog()
        with app_module.batch_catalog.connection(app_module.Config.INSTANCE_DIR) as connection:
            connection.execute(
                "UPDATE transfer_slides SET accession=?, accession_key=? WHERE source_row=1",
                ("NP25-1000", "np25-1000"),
            )

        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        self.assertEqual(["np25-100"],
                         [row["accession_key"] for row in search["accessions"]])
        self.assertEqual([], self.client.get("/accessions/search?q=NP25-10").get_json()["accessions"])
        self.assertEqual([], self.client.get("/accessions/search?q=25-100").get_json()["accessions"])
        second = app_module.batch_catalog.search_accessions(
            app_module.Config.INSTANCE_DIR, "NP25-100", limit=1, offset=1
        )
        self.assertEqual([], second)
        with mock.patch.object(app_module, "_tq_prepare_catalog") as prepare:
            self.client.get("/accessions/search?q=MISSING")
            prepare.assert_not_called()

    def test_accession_editor_renames_accession_and_sdl_rows(self):
        self.catalog()
        page = self.client.get("/accessions").data
        self.assertIn(b'data-field="AccessionID"', page)
        self.assertNotIn(b'<option value="AccessionID">', page)
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        edit = {"accession_keys": ["np25-100"], "versions": search["versions"],
                "changes": {"AccessionID": "NP25-101"}}
        preview = self.client.post("/accessions/preview", json=edit)
        self.assertEqual(200, preview.status_code, preview.get_json())
        self.assertEqual(2, preview.get_json()["changed_slides"])
        self.assertEqual("NP25-100", preview.get_json()["slides"][0]["before"]["AccessionID"])
        self.assertEqual("NP25-101", preview.get_json()["slides"][0]["after"]["AccessionID"])
        self.assertEqual(202, self.client.post("/accessions/update", json=edit).status_code)
        job = self.wait_for_accession_catalog()
        self.assertEqual({"np25-100": "np25-101"}, job["renamed"])
        self.assertEqual([], self.client.get("/accessions/search?q=NP25-100").get_json()["accessions"])
        renamed = self.client.get("/accessions/search?q=NP25-101").get_json()
        self.assertEqual(2, len(renamed["slides"]))
        workbook = load_workbook(self.sdl_path)
        try:
            self.assertEqual("NP25-101", workbook.active.cell(2, app_module.SDL_HEADERS.index("Accession ID") + 1).value)
        finally:
            workbook.close()

    def test_accession_editor_rejects_rename_to_existing_accession(self):
        self.catalog()
        batch_id = app_module.batch_catalog.list_batches(app_module.Config.INSTANCE_DIR)[0]["public_id"]
        fields, rows, _ = app_module._load_batch_document(batch_id, "name_mapping")
        rows[1]["AccessionID"] = "NP25-101"
        app_module._replace_batch_document(batch_id, "name_mapping", fields, rows)
        app_module._tq_prepare_catalog()
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        edit = {"accession_keys": ["np25-100"], "versions": search["versions"],
                "changes": {"AccessionID": "NP25-101"}}
        self.assertEqual(400, self.client.post("/accessions/preview", json=edit).status_code)
        edit["accession_keys"] = ["np25-100", "np25-101"]
        self.assertEqual(400, self.client.post("/accessions/preview", json=edit).status_code)

    def test_accession_editor_rejects_sdl_only_name_collision(self):
        self.catalog()
        workbook = load_workbook(self.sdl_path)
        worksheet = workbook.active
        worksheet.cell(3, app_module.SDL_HEADERS.index("Accession ID") + 1).value = "NP25-101"
        workbook.save(self.sdl_path)
        workbook.close()
        app_module._tq_prepare_catalog()
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        edit = {"accession_keys": ["np25-100"], "versions": search["versions"],
                "changes": {"AccessionID": "NP25-101"}}
        preview = self.client.post("/accessions/preview", json=edit)
        self.assertEqual(409, preview.status_code)
        self.assertIn("Slide Digitization Log", preview.get_json()["error"])

    def test_accession_editor_job_survives_page_navigation(self):
        self.catalog()
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        key = search["accessions"][0]["accession_key"]
        edit = {"accession_keys": [key], "loaded_keys": [key],
                "versions": search["versions"], "changes": {"Organ": "BREAST"}}
        entered, release = threading.Event(), threading.Event()
        rebuild = app_module._tq_rebuild_catalog

        def paused_rebuild(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return rebuild(*args, **kwargs)

        try:
            with mock.patch.object(app_module, "_tq_rebuild_catalog", side_effect=paused_rebuild):
                started = self.client.post("/accessions/update", json=edit)
                self.assertEqual(202, started.status_code, started.get_json())
                self.assertTrue(entered.wait(10))
                self.assertEqual(200, self.client.get("/accessions").status_code)
                job = self.client.get("/accessions/job?include_selection=1").get_json()
                self.assertEqual("catalog_syncing", job["status"])
                self.assertEqual([key], job["accession_keys"])
                self.assertEqual([key], job["loaded_keys"])
                self.assertEqual(409, self.client.post(
                    "/accessions/export/metadata", json={"accession_keys": [key]}).status_code)
                queued = self.client.post("/accessions/update", json={
                    **edit, "changes": {"PID": "CCCCCC"},
                })
                self.assertEqual(202, queued.status_code)
                self.assertEqual(1, queued.get_json()["position"])
                self.assertEqual(1, self.client.get("/accessions/job").get_json()["queued_count"])
                release.set()
                finished = self.wait_for_accession_catalog()
                self.assertTrue(finished["catalog_synced_at"])
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    restored = self.client.post("/accessions/selection", json={
                        "accession_keys": job["accession_keys"],
                    }).get_json()
                    if restored["slides"][0]["pid"] == "CCCCCC":
                        break
                    time.sleep(0.02)
                self.assertEqual("CCCCCC", restored["slides"][0]["pid"])
                restored = self.client.post("/accessions/selection", json={
                    "accession_keys": job["accession_keys"],
                }).get_json()
                self.assertEqual("BREAST", restored["slides"][0]["organ"])
        finally:
            release.set()

    def test_accession_editor_exports_catalog_while_sdl_syncs(self):
        self.catalog()
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        key = search["accessions"][0]["accession_key"]
        edit = {
            "accession_keys": [key],
            "versions": search["versions"],
            "changes": {"Organ": "BREAST", "Type": "RETRO"},
        }
        entered, release = threading.Event(), threading.Event()
        update_sdl = app_module._accession_edit_sdl

        def paused_sdl(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return update_sdl(*args, **kwargs)

        try:
            with mock.patch.object(app_module, "_accession_edit_sdl", side_effect=paused_sdl):
                started = self.client.post("/accessions/update", json=edit)
                self.assertEqual(202, started.status_code, started.get_json())
                self.assertTrue(entered.wait(10))

                job = self.client.get("/accessions/job").get_json()
                self.assertEqual("sdl_syncing", job["status"])
                self.assertTrue(job["catalog_synced_at"])
                metadata = self.client.post(
                    "/accessions/export/metadata", json={"accession_keys": [key]}
                )
                self.assertEqual(200, metadata.status_code)
                rows = list(csv.DictReader(io.StringIO(metadata.get_data(as_text=True))))
                self.assertTrue(all(
                    row["organ"] == "BREAST" and row["sdl_types"] == "RETRO"
                    for row in rows
                ))

                workbook = load_workbook(self.sdl_path)
                self.assertEqual(
                    "PROSP",
                    workbook.active.cell(2, app_module.SDL_HEADERS.index("Type") + 1).value,
                )
                workbook.close()

                release.set()
                self.wait_for_accession_catalog()
                workbook = load_workbook(self.sdl_path)
                self.assertEqual(
                    "RETRO",
                    workbook.active.cell(2, app_module.SDL_HEADERS.index("Type") + 1).value,
                )
                workbook.close()
        finally:
            release.set()

    def test_accession_editor_can_save_again_before_batch_file_export(self):
        self.catalog()
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        key = search["accessions"][0]["accession_key"]
        first = {"accession_keys": [key], "versions": search["versions"],
                 "changes": {"Organ": "BREAST"}}
        with mock.patch.object(app_module.batch_catalog, "claim_export", return_value=None):
            self.assertEqual(202, self.client.post("/accessions/update", json=first).status_code)
            self.wait_for_accession_catalog()
            status = self.client.post(
                "/accessions/sync", json={"accession_keys": [key]}
            ).get_json()
            self.assertTrue(status["ready"])
            self.assertEqual(1, status["pending_files"])
            second = {"accession_keys": [key], "versions": status["versions"],
                      "changes": {"PID": "CCCCCC"}}
            self.assertEqual(200, self.client.post("/accessions/preview", json=second).status_code)
            self.assertEqual(202, self.client.post("/accessions/update", json=second).status_code)
            self.wait_for_accession_catalog()
            _, file_rows = renaming.read_csv(self.batch / "name_mapping.csv")
            self.assertEqual("BRAIN", file_rows[0]["Organ"])
            self.assertEqual("AAAAAA", file_rows[0]["PID"])
        app_module._drain_document_exports()
        _, file_rows = renaming.read_csv(self.batch / "name_mapping.csv")
        self.assertEqual("BREAST", file_rows[0]["Organ"])
        self.assertEqual("CCCCCC", file_rows[0]["PID"])

    def test_accession_editor_stages_different_fields_per_slide(self):
        self.catalog()
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        slides = search["slides"]
        self.assertEqual("B4", slides[0]["block_number"])
        self.assertIn("timepoint", slides[0])
        edit = {
            "accession_keys": [search["accessions"][0]["accession_key"]],
            "versions": search["versions"], "changes": {},
            "slide_changes": {
                slides[0]["id"]: {"BlockNumber": "B9"},
                slides[1]["id"]: {"PID": "DDDDDD"},
            },
        }
        preview = self.client.post("/accessions/preview", json=edit)
        self.assertEqual(200, preview.status_code, preview.get_json())
        self.assertEqual(2, preview.get_json()["changed_slides"])
        self.assertEqual(202, self.client.post("/accessions/update", json=edit).status_code)
        self.wait_for_accession_catalog()
        updated = self.client.post("/accessions/selection", json={
            "accession_keys": edit["accession_keys"],
        }).get_json()["slides"]
        by_id = {slide["id"]: slide for slide in updated}
        self.assertEqual("B9", by_id[slides[0]["id"]]["block_number"])
        self.assertEqual("DDDDDD", by_id[slides[1]["id"]]["pid"])
        self.assertEqual(slides[1]["block_number"], by_id[slides[1]["id"]]["block_number"])

    def test_accession_editor_exports_other_accession_during_sync(self):
        self.catalog()
        batch_id = app_module.batch_catalog.list_batches(app_module.Config.INSTANCE_DIR)[0]["public_id"]
        fields, rows, _ = app_module._load_batch_document(batch_id, "name_mapping")
        rows[1]["AccessionID"] = "NP25-101"
        rows[1]["NewName"] = renaming.build_new_name(rows[1])
        app_module._replace_batch_document(batch_id, "name_mapping", fields, rows)
        app_module._tq_prepare_catalog()
        first = self.client.get("/accessions/search?q=NP25-100").get_json()
        other = self.client.get("/accessions/search?q=NP25-101").get_json()
        entered, release = threading.Event(), threading.Event()
        rebuild = app_module._tq_rebuild_catalog

        def paused_rebuild(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return rebuild(*args, **kwargs)

        try:
            with mock.patch.object(app_module, "_tq_rebuild_catalog", side_effect=paused_rebuild):
                edit = {"accession_keys": [first["accessions"][0]["accession_key"]],
                        "versions": first["versions"], "changes": {"Organ": "BREAST"}}
                self.assertEqual(202, self.client.post("/accessions/update", json=edit).status_code)
                self.assertTrue(entered.wait(10))
                export = self.client.post("/accessions/export/metadata", json={
                    "accession_keys": [other["accessions"][0]["accession_key"]],
                })
                self.assertEqual(200, export.status_code, export.get_json() if export.is_json else "")
                self.assertEqual("NP25-101", list(csv.DictReader(
                    io.StringIO(export.get_data(as_text=True))))[0]["accession"])
                release.set()
                self.wait_for_accession_catalog()
        finally:
            release.set()

    def test_accession_editor_allows_sdl_change_after_preview(self):
        self.catalog()
        search = self.client.get("/accessions/search?q=NP25-100").get_json()
        edit = {"accession_keys": [search["accessions"][0]["accession_key"]],
                "versions": search["versions"], "changes": {"Organ": "BREAST"}}
        preview = self.client.post("/accessions/preview", json=edit).get_json()
        stat = self.sdl_path.stat()
        os.utime(self.sdl_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        response = self.client.post("/accessions/update", json=edit)
        self.assertEqual(202, response.status_code)
        self.wait_for_accession_catalog()

    def test_accession_editor_bulk_organ_update_over_thousand_accessions(self):
        self.catalog()
        batch_id = app_module.batch_catalog.list_batches(app_module.Config.INSTANCE_DIR)[0]["public_id"]
        fields, rows, _ = app_module._load_batch_document(batch_id, "name_mapping")
        accessions = []
        for number in range(1, 1002):
            accession = f"NP25-{number:04d}"
            accessions.append(accession)
            pid = "".join(chr(65 + number // 26 ** power % 26) for power in range(5, -1, -1))
            row = mapping_row(fr"D:\scanner\misc\bulk-{number}.svs", pid, "001")
            row["AccessionID"] = accession
            row["NewName"] = renaming.build_new_name(row)
            rows.append(row)
        app_module._replace_batch_document(batch_id, "name_mapping", fields, rows)
        app_module._tq_prepare_catalog()

        first_page = self.client.get("/accessions/search?offset=0").get_json()
        second_page = self.client.get("/accessions/search?offset=200").get_json()
        self.assertEqual(200, len(first_page["accessions"]))
        self.assertTrue(first_page["has_more"])
        self.assertEqual(200, len(second_page["accessions"]))

        imported = self.client.post("/accessions/file", json={
            "name": "bulk.txt", "text": "\n".join(accessions),
        })
        self.assertEqual(1001, imported.get_json()["found"])
        keys = [row["accession_key"] for row in imported.get_json()["accessions"]]
        status = self.client.post("/accessions/sync", json={
            "accession_keys": keys, "include_slides": False,
        }).get_json()
        self.assertTrue(status["ready"])
        self.assertNotIn("slides", status)
        edit = {
            "accession_keys": keys,
            "versions": status["versions"],
            "changes": {"Organ": "BREAST"},
        }
        preview = self.client.post("/accessions/preview", json=edit)
        self.assertEqual(200, preview.status_code, preview.get_json())
        self.assertEqual(1001, preview.get_json()["changed_slides"])
        updated = self.client.post("/accessions/update", json=edit)
        self.assertEqual(202, updated.status_code, updated.get_json())
        self.wait_for_accession_catalog()
        exported = self.client.post("/accessions/export/metadata", json={
            "accession_keys": keys,
        })
        self.assertEqual(200, exported.status_code)
        metadata = list(csv.DictReader(io.StringIO(exported.get_data(as_text=True))))
        self.assertEqual(1001, len([row for row in metadata if row["accession"] in accessions]))
        self.assertTrue(all(row["organ"] == "BREAST" for row in metadata))
        self.assertEqual(200, self.client.post("/accessions/export/copath", json={
            "accession_keys": keys,
        }).status_code)

    def search(self, filters=None, selected_ids=None, accessions=None):
        payload = (
            {"selected_ids": selected_ids}
            if selected_ids is not None
            else {"filters": filters or {}}
        )
        if accessions is not None:
            payload["accessions"] = accessions
        return self.client.post("/tq/catalog/search", json=payload)

    def write_copath_record(self, **values):
        row = {field: "" for field in renaming.COPATH_FIELDS}
        row.update(
            {
                "accession_id": "NP25-100",
                "mrn": "12345678",
                "patient_name": "PATIENT, TEST",
                "report": "Final diagnosis text",
                "organ": "BRAIN",
                "PID": "AAAAAA",
            }
        )
        row.update(values)
        write_csv(
            self.batch / "pending_CoPath_data.csv",
            renaming.COPATH_FIELDS,
            [row],
        )
        return row

    def write_tq_result(self, local_path, status="SUCCESS"):
        directory = self.tq_home / "pusher_logs" / "transfer" / "2026-07-20"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "2026-07-20_transfer.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(
                app_module.json.dumps(
                    {
                        "timestamp": "2026-07-20T12:00:00Z",
                        "file_name": Path(local_path).name,
                        "remote_path": f"/transfer/{Path(local_path).name}.ready",
                        "local_path": str(local_path),
                        "bytes_transferred": 1,
                        "bitrate": 1.0,
                        "status": status,
                    }
                )
                + "\n"
            )
        return path

    def test_catalog_builds_complete_transfer_rows_and_destination(self):
        slides = self.catalog()

        self.assertEqual("2026-07-20", slides[0]["digitization_date"])
        self.assertEqual(["PROSP"], slides[0]["sdl_types"])
        self.assertEqual("HE", slides[0]["stain"])
        self.assertEqual("001", slides[0]["section_count"])
        self.assertEqual(
            "destination/BRAIN/AAAAAA",
            app_module._tq_destination_dir("destination", slides[0]),
        )
        with self.assertRaises(app_module.TQError):
            app_module._tq_destination_dir("../outside", slides[0])

    def test_catalog_accepts_legacy_mapping_without_name_edited(self):
        batches, _ = app_module.discover_batches()
        batch_id = batches[0].id
        fields, rows, _ = app_module._load_batch_document(batch_id, "name_mapping")
        self.assertNotIn("NameEdited", fields)
        app_module._replace_batch_document(batch_id, "name_mapping", fields, rows)

        slides, warnings = app_module._tq_catalog()

        self.assertEqual([], warnings)
        self.assertEqual(2, len(slides))

    def test_search_returns_image_links_without_loading_copath_data(self):
        self.catalog()

        with mock.patch.object(
            app_module.batch_catalog, "accession_history"
        ) as accession_history:
            response = self.search()

        slide = response.get_json()["slides"][0]
        accession_history.assert_not_called()
        self.assertEqual("SS12797", slide["scanner_name"])
        self.assertEqual("2026-07-20", slide["batch_label"])
        self.assertNotIn("copath_data", slide)
        for key in ("label_image_url", "macro_image_url"):
            image = self.client.get(slide[key])
            self.assertEqual(200, image.status_code)
            image.close()

    def test_search_omits_unsafe_or_mismatched_image_paths(self):
        slides = self.catalog()
        app_module.batch_catalog.update_document_rows(
            app_module.Config.INSTANCE_DIR,
            slides[0]["batch_id"],
            "enriched",
            {
                0: {"label_path": "../secret.png"},
                1: {"original_slide_path": "other.svs"},
            },
        )

        response_slides = self.search().get_json()["slides"]

        self.assertEqual("", response_slides[0]["label_image_url"])
        self.assertEqual("", response_slides[1]["macro_image_url"])

    def test_catalog_includes_untyped_accessions_as_none(self):
        workbook = load_workbook(self.sdl_path)
        worksheet = workbook[app_module.Config.SDL_SHEET_NAME]
        columns = app_module._sdl_header_columns(worksheet)
        worksheet.cell(row=2, column=columns["Type"]).value = "   "
        workbook.save(self.sdl_path)
        workbook.close()

        slides, warnings = app_module._tq_catalog()

        self.assertEqual([], warnings)
        self.assertEqual(2, len(slides))
        self.assertTrue(all(slide["sdl_types"] == ["NONE"] for slide in slides))

        workbook = load_workbook(self.sdl_path)
        worksheet = workbook[app_module.Config.SDL_SHEET_NAME]
        worksheet.delete_rows(2)
        workbook.save(self.sdl_path)
        workbook.close()

        missing_slides, missing_warnings = app_module._tq_catalog()

        self.assertEqual([], missing_warnings)
        self.assertEqual(2, len(missing_slides))
        self.assertTrue(
            all(slide["sdl_types"] == ["NONE"] for slide in missing_slides)
        )
        response = self.search()
        self.assertEqual(200, response.status_code)
        self.assertTrue(
            all(
                slide["sdl_types"] == ["NONE"]
                for slide in response.get_json()["slides"]
            )
        )

    def test_catalog_uses_first_type_and_warns_about_legacy_conflict(self):
        workbook = load_workbook(self.sdl_path)
        worksheet = workbook[app_module.Config.SDL_SHEET_NAME]
        for slide_type in ("SEMINOMA", None):
            row = [None] * len(app_module.SDL_HEADERS)
            row[app_module.SDL_HEADERS.index("Accession ID")] = "NP25-100"
            row[app_module.SDL_HEADERS.index("Type")] = slide_type
            row[app_module.SDL_HEADERS.index("Scanner")] = "RSCH1 (SS12797)"
            row[app_module.SDL_HEADERS.index("Date Loaded")] = "2026-07-20"
            worksheet.append(row)
        workbook.save(self.sdl_path)
        workbook.close()

        slides, warnings = app_module._tq_catalog()
        response = self.search()

        self.assertEqual(["PROSP"], slides[0]["sdl_types"])
        self.assertIn("contrasting Types", warnings[0])
        self.assertIn("row 2 (PROSP)", warnings[0])
        self.assertIn("row 3 (SEMINOMA)", warnings[0])
        self.assertEqual(200, response.status_code)
        self.assertEqual(
            ["PROSP"], response.get_json()["slides"][0]["sdl_types"]
        )

    def test_types_are_isolated_by_scanner_date_batch(self):
        other_batch = self.batch.parent / "2026-07-21"
        (other_batch / "label").mkdir(parents=True)
        (other_batch / "macro").mkdir()
        write_csv(
            other_batch / "enriched.csv",
            ["AccessionID", "Stain", "BlockNumber", "ParsingQCPassed", "original_slide_path"],
            [{
                "AccessionID": "NP25-100", "Stain": "HE", "BlockNumber": "B4",
                "ParsingQCPassed": "TRUE", "original_slide_path": "three.svs",
            }],
        )
        write_csv(
            other_batch / "completed_stages.csv",
            ["QC", "Renamed"],
            [{"QC": "True", "Renamed": "True"}],
        )
        renaming.atomic_write(
            other_batch / "name_mapping.csv",
            renaming.MAPPING_FIELDS,
            [mapping_row(r"D:\scanner\misc\three.svs", "AAAAAA", "003")],
        )
        workbook = load_workbook(self.sdl_path)
        worksheet = workbook[app_module.Config.SDL_SHEET_NAME]
        row = [None] * len(app_module.SDL_HEADERS)
        row[app_module.SDL_HEADERS.index("Accession ID")] = "NP25-100"
        row[app_module.SDL_HEADERS.index("Type")] = "SEMINOMA"
        row[app_module.SDL_HEADERS.index("Scanner")] = "RSCH1 (SS12797)"
        row[app_module.SDL_HEADERS.index("Date Loaded")] = "2026-07-21"
        worksheet.append(row)
        workbook.save(self.sdl_path)
        workbook.close()
        app_module.batch_contexts.clear()
        app_module.reconcile_batch_catalog()
        batches, _ = app_module.discover_batches()
        for batch in batches:
            app_module.batch_catalog.update_stages(
                app_module.Config.INSTANCE_DIR,
                batch.id,
                qc_complete=True,
                renamed_complete=True,
            )

        slides, warnings = app_module._tq_catalog()

        self.assertEqual([], warnings)
        by_date = {
            date: {slide["sdl_types"][0] for slide in slides if slide["digitization_date"] == date}
            for date in ("2026-07-20", "2026-07-21")
        }
        self.assertEqual({"PROSP"}, by_date["2026-07-20"])
        self.assertEqual({"SEMINOMA"}, by_date["2026-07-21"])

    def test_catalog_matches_type_across_overnight_scan(self):
        workbook = load_workbook(self.sdl_path)
        worksheet = workbook[app_module.Config.SDL_SHEET_NAME]
        columns = app_module._sdl_header_columns(worksheet)
        worksheet.cell(row=2, column=columns["Date Loaded"]).value = "2026-07-19"
        worksheet.cell(row=2, column=columns["Date Unloaded"]).value = "2026-07-20"
        workbook.save(self.sdl_path)
        workbook.close()

        slides = self.catalog()

        self.assertTrue(all(slide["sdl_types"] == ["PROSP"] for slide in slides))

    def test_catalog_does_not_guess_between_overlapping_types(self):
        workbook = load_workbook(self.sdl_path)
        worksheet = workbook[app_module.Config.SDL_SHEET_NAME]
        columns = app_module._sdl_header_columns(worksheet)
        worksheet.cell(row=2, column=columns["Date Loaded"]).value = "2026-07-18"
        worksheet.cell(row=2, column=columns["Date Unloaded"]).value = "2026-07-20"
        row = [None] * len(app_module.SDL_HEADERS)
        row[app_module.SDL_HEADERS.index("Accession ID")] = "NP25-100"
        row[app_module.SDL_HEADERS.index("Type")] = "SEMINOMA"
        row[app_module.SDL_HEADERS.index("Scanner")] = "RSCH1 (SS12797)"
        row[app_module.SDL_HEADERS.index("Date Loaded")] = "2026-07-19"
        row[app_module.SDL_HEADERS.index("Date Unloaded")] = "2026-07-20"
        worksheet.append(row)
        workbook.save(self.sdl_path)
        workbook.close()

        slides = self.catalog()

        self.assertTrue(all(slide["sdl_types"] == ["NONE"] for slide in slides))

    def test_page_contains_client_filters_and_transfer_navigation(self):
        self.catalog()
        response = self.client.get("/tq")
        options = self.client.get("/tq/catalog/options")
        catalog = self.search()

        self.assertEqual(200, response.status_code)
        self.assertIn(b"Transfers", response.data)
        self.assertIn(b"Review Transfer", response.data)
        self.assertIn(b'data-exact="sdl_types"', response.data)
        self.assertIn(b'class="filter-row exact-filter-row"', response.data)
        self.assertIn(b'class="filter-row date-filter-row"', response.data)
        self.assertIn(b'id="text-filter-groups"', response.data)
        self.assertIn(b'id="accession-ids"', response.data)
        self.assertIn(b'id="accession-file" type="file" accept=".txt,.csv"', response.data)
        self.assertIn(b'id="accession-file-summary"', response.data)
        self.assertIn(b"text:await file.text()", response.data)
        self.assertIn(b"Found ${data.file_accessions.found}/${data.file_accessions.requested}", response.data)
        self.assertIn(b'<button id="search-button" type="submit">', response.data)
        self.assertIn(b"All batches", response.data)
        self.assertIn(b"All types", response.data)
        self.assertIn(b"All to load every slide", response.data)
        self.assertIn(b"Choose filters, then Search.", response.data)
        self.assertIn(b"conditionActions", response.data)
        self.assertIn(b"rowActions", response.data)
        self.assertEqual(2, response.data.count(b"['and','or'].forEach"))
        self.assertIn(b"textFilterPayload", response.data)
        self.assertEqual("no-store", options.headers["Cache-Control"])
        self.assertEqual(["BRAIN"], options.get_json()["options"]["organ"])
        self.assertEqual("no-store", catalog.headers["Cache-Control"])
        self.assertEqual("AAAAAA", catalog.get_json()["slides"][0]["pid"])

    def test_catalog_search_applies_server_side_filters(self):
        self.catalog()
        response = self.search(
            {
                "exact": {"organ": "BRAIN", "sdl_types": "PROSP"},
                "dates": {
                    "accession_start": "2025-01-01",
                    "accession_end": "2025-01-01",
                    "digitization_start": "2026-07-20",
                    "digitization_end": "2026-07-20",
                },
                "text_groups": [
                    {
                        "operator": "",
                        "conditions": [
                            {"operator": "", "field": "stain", "term": "missing"},
                            {"operator": "or", "field": "section_count", "term": "002"},
                        ],
                    }
                ],
            }
        )

        self.assertEqual(200, response.status_code)
        slides = response.get_json()["slides"]
        self.assertEqual(["002"], [slide["section_count"] for slide in slides])

        all_slides = self.search()
        self.assertEqual(2, len(all_slides.get_json()["slides"]))

    def test_accession_file_search_parses_csv_and_reports_found_rows(self):
        self.catalog()

        response = self.search(
            accessions={
                "manual": "missing-manual\n",
                "file": {
                    "name": "cohort.CSV",
                    "text": "\ufeffaccession_id\r\n np25-100 \r\nmissing-file\nNP25-100\n\n",
                },
            }
        )

        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertEqual(2, len(payload["slides"]))
        self.assertEqual({"requested": 3, "found": 2}, payload["file_accessions"])
        self.assertEqual([], payload["warnings"])

    def test_accession_search_combines_with_existing_filters(self):
        self.catalog()

        response = self.search(
            filters={
                "text_groups": [
                    {
                        "operator": "",
                        "conditions": [
                            {
                                "operator": "",
                                "field": "section_count",
                                "term": "002",
                            }
                        ],
                    }
                ]
            },
            accessions={
                "manual": "missing",
                "file": {"name": "cohort.txt", "text": "NP25-100\n"},
            },
        )

        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertEqual(["002"], [slide["section_count"] for slide in payload["slides"]])
        self.assertEqual({"requested": 1, "found": 1}, payload["file_accessions"])

    def test_empty_accession_file_does_not_run_unfiltered_search(self):
        self.catalog()

        response = self.search(
            accessions={
                "manual": "",
                "file": {"name": "cohort.csv", "text": "accession_id\n\n"},
            }
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual([], response.get_json()["slides"])
        self.assertEqual(
            {"requested": 0, "found": 0},
            response.get_json()["file_accessions"],
        )

    def test_accession_search_validates_file_and_entry_limits(self):
        self.catalog()

        wrong_type = self.search(
            accessions={
                "file": {"name": "cohort.xlsx", "text": "NP25-100"}
            }
        )
        long_id = self.search(accessions={"manual": "x" * 201})
        too_many = self.search(accessions={"manual": "x\n" * 10_001})

        self.assertEqual(400, wrong_type.status_code)
        self.assertIn(".txt or .csv", wrong_type.get_json()["message"])
        self.assertEqual(400, long_id.status_code)
        self.assertEqual(400, too_many.status_code)
        self.assertIn("10,000", too_many.get_json()["message"])

    def test_accession_search_supports_ten_thousand_entries(self):
        self.catalog()
        accessions = ["NP25-100"] + [
            f"missing-{index}" for index in range(9_999)
        ]

        response = self.search(accessions={"manual": "\n".join(accessions)})

        self.assertEqual(200, response.status_code)
        self.assertEqual(2, len(response.get_json()["slides"]))

    def test_catalog_search_rejects_invalid_filters(self):
        self.catalog()

        backwards = self.search(
            {"dates": {"accession_start": "2025-02-01", "accession_end": "2025-01-01"}}
        )
        unknown = self.search({"exact": {"unknown": "value"}})

        self.assertEqual(400, backwards.status_code)
        self.assertIn("must not be after", backwards.get_json()["message"])
        self.assertEqual(400, unknown.status_code)

    def test_unchanged_catalog_is_served_without_reparsing_mapping(self):
        self.catalog()

        with mock.patch.object(
            app_module.renaming,
            "read_csv",
            wraps=app_module.renaming.read_csv,
        ) as read_csv:
            slides, warnings = app_module._tq_catalog()

        self.assertEqual([], warnings)
        self.assertEqual(2, len(slides))
        read_csv.assert_not_called()

    def test_catalog_endpoints_only_read_stored_snapshot(self):
        self.catalog()
        with mock.patch.object(
            app_module,
            "_tq_prepare_catalog",
            side_effect=AssertionError("request refreshed catalog"),
        ):
            options = self.client.get("/tq/catalog/options")
            response = self.search()

        self.assertEqual(200, options.status_code)
        self.assertEqual(["BRAIN"], options.get_json()["options"]["organ"])
        self.assertEqual(200, response.status_code)
        self.assertEqual(2, len(response.get_json()["slides"]))

    def test_missing_filter_cache_does_not_block_unfiltered_search(self):
        self.catalog()
        app_module.batch_catalog.set_metadata(
            app_module.Config.INSTANCE_DIR, "transfer_filter_options", "invalid"
        )

        options = self.client.get("/tq/catalog/options")
        response = self.search()

        self.assertEqual({}, options.get_json()["options"])
        self.assertIn("updating", options.get_json()["warnings"][0])
        self.assertEqual(2, len(response.get_json()["slides"]))

    def test_transfer_catalog_uses_existing_renamed_complete_state(self):
        self.catalog()
        batch_id = app_module.discover_batches()[0][0].id

        app_module.batch_catalog.update_stages(
            app_module.Config.INSTANCE_DIR, batch_id, renamed_complete=False
        )
        hidden, _ = app_module._tq_catalog()
        app_module.batch_catalog.update_stages(
            app_module.Config.INSTANCE_DIR, batch_id, renamed_complete=True
        )
        visible, _ = app_module._tq_catalog()

        self.assertEqual([], hidden)
        self.assertEqual(2, len(visible))

    def test_large_transfer_catalog_loads_rows_only_after_search(self):
        prototype = self.catalog()[0]
        slides = []
        for index in range(7000):
            slide = dict(prototype)
            slide["id"] = f"{index:024x}"
            slide["destination_name"] = f"slide-{index:05d}.svs"
            slide["original_path"] = f"D:/scanner/slide-{index:05d}.svs"
            slides.append(slide)

        with mock.patch.object(
            app_module.batch_catalog, "list_transfer_slides", return_value=slides
        ) as list_slides:
            page = self.client.get("/tq")
            self.assertEqual(0, list_slides.call_count)
            catalog = self.search()

        self.assertEqual(200, page.status_code)
        self.assertEqual(7000, len(catalog.get_json()["slides"]))
        self.assertNotIn(b'class="slide-checkbox"', page.data)
        self.assertIn(b"const overscan = 8", page.data)
        self.assertIn(b"displayRows.length * rowHeight", page.data)
        self.assertIn(b"expandedGroups.clear()", page.data)

    def test_draft_accepts_selection_larger_than_rendered_viewport(self):
        prototype = self.catalog()[0]
        slides = []
        for index in range(300):
            slide = dict(prototype)
            slide["id"] = f"{index:024x}"
            slides.append(slide)

        response = self.client.post(
            "/tq/draft",
            json={"selected_ids": [slide["id"] for slide in slides], "phase": "select"},
        )

        self.assertEqual(200, response.status_code)
        with app_module._tq_state_lock:
            self.assertEqual(
                300,
                len(app_module._tq_drafts[self.user.id]["selected_ids"]),
            )

    def test_review_uses_persisted_virtual_table_selection(self):
        slides = self.catalog()
        self.client.post(
            "/tq/draft",
            json={"selected_ids": [slides[0]["id"]], "phase": "select"},
        )

        response = self.client.post("/tq/review", data={})

        self.assertEqual(302, response.status_code)
        with app_module._tq_state_lock:
            draft = app_module._tq_drafts[self.user.id]
            self.assertEqual({slides[0]["id"]}, draft["selected_ids"])
            self.assertEqual("review", draft["phase"])

    def test_transfer_options_default_and_persist_in_draft(self):
        slides = self.catalog()
        self.client.post("/tq/review", data={"slide_id": slides[0]["id"]})

        response = self.client.get("/tq?view=review")
        self.assertIn(b'id="include-copath"', response.data)
        checked_markup = (
            b'id="include-copath" name="include_copath" '
            b'type="checkbox" value="1" checked'
        )
        self.assertNotIn(checked_markup, response.data)
        self.assertIn(
            b'id="deidentify" name="deidentify" type="checkbox" value="1" checked',
            response.data,
        )
        self.assertIn(
            b'id="batch-size" name="batch_size" type="number" min="1" step="1" value="10"',
            response.data,
        )

        draft_response = self.client.post(
            "/tq/draft",
            json={
                "include_copath": True,
                "deidentify": True,
                "batch_size": "50",
                "phase": "review",
            },
        )
        self.assertEqual(200, draft_response.status_code)
        response = self.client.get("/tq?view=review")
        self.assertIn(checked_markup, response.data)
        self.assertIn(
            b'id="deidentify" name="deidentify" type="checkbox" value="1" checked',
            response.data,
        )
        self.assertIn(b'value="50"', response.data)

        invalid = self.client.post("/tq/draft", json={"include_copath": "yes"})
        self.assertEqual(400, invalid.status_code)
        self.assertEqual(
            400,
            self.client.post("/tq/draft", json={"deidentify": "yes"}).status_code,
        )
        self.assertEqual(
            400,
            self.client.post("/tq/draft", json={"batch_size": 0}).status_code,
        )

    def test_transfer_console_uses_ansi_renderer(self):
        job = SimpleNamespace(
            id="ansi-job",
            owner_id=self.user.id,
            status="running",
            log_path=None,
        )
        with app_module._tq_state_lock:
            app_module._tq_jobs[job.id] = job
        with self.client.session_transaction() as session:
            session["tq_job_id"] = job.id

        response = self.client.get("/tq")

        self.assertEqual(200, response.status_code)
        self.assertIn(b"function appendAnsiOutput(text)", response.data)
        self.assertIn(b"applyAnsiCodes", response.data)
        self.assertIn(b"appendChild(span)", response.data)
        self.assertNotIn(
            b"consoleElement.textContent += data.output", response.data
        )
        self.assertIn(b">Stop transfer</button>", response.data)

    def test_stop_transfer_terminates_process_and_marks_job_interrupted(self):
        process = mock.Mock()
        process.poll.return_value = None
        job = app_module.TQJob(
            "stoppable-job", self.user.id, process, [], []
        )
        with app_module._tq_state_lock:
            app_module._tq_jobs[job.id] = job
            app_module._tq_active_job_id = job.id

        response = self.client.post(f"/tq/jobs/{job.id}/stop")

        self.assertEqual(302, response.status_code)
        self.assertTrue(job.cancel_requested.is_set())
        process.terminate.assert_called_once_with()
        self.assertIn("Stop requested by user.", job.output)
        with (
            mock.patch.object(
                app_module, "_tq_write_transfer_log", return_value=self.root / "log.csv"
            ),
            mock.patch.object(app_module, "_tq_update_sdl_push_status", return_value=0),
        ):
            app_module._tq_finalize_pipeline(job)
        self.assertEqual("interrupted", job.status)
        self.assertEqual(130, job.return_code)

    def test_transfer_history_keeps_application_sidebar_vertical(self):
        response = self.client.get("/tq/history")

        self.assertEqual(200, response.status_code)
        self.assertIn(b"header nav{display:flex;gap:16px}", response.data)
        self.assertNotIn(b"}nav{display:flex;gap:16px}", response.data)

    def test_catalog_endpoint_requires_login(self):
        anonymous = app_module.app.test_client()
        options = anonymous.get("/tq/catalog/options")
        search = anonymous.post("/tq/catalog/search", json={"filters": {}})
        self.assertEqual(302, options.status_code)
        self.assertEqual(302, search.status_code)

    def test_review_and_transfer_route_use_authoritative_mapping_values(self):
        slides = self.catalog()
        with mock.patch.object(
            app_module,
            "_tq_prepare_catalog",
            side_effect=AssertionError("request refreshed transfer catalog"),
        ):
            response = self.client.post(
                "/tq/review", data={"slide_id": slides[0]["id"]}
            )
            self.assertEqual(302, response.status_code)
            fake_job = SimpleNamespace(id="job-id", status="running")
            with mock.patch.object(
                app_module, "_start_tq_job", return_value=fake_job
            ) as start:
                response = self.client.post(
                    "/tq/transfer",
                    data={"destination_dir": "destination"},
                )

        self.assertEqual(302, response.status_code)
        launched = start.call_args.args[1]
        self.assertEqual("BRAIN", launched[0]["organ"])
        self.assertEqual("AAAAAA", launched[0]["pid"])
        self.assertEqual(
            "destination/BRAIN/AAAAAA", launched[0]["destination_dir"]
        )
        self.assertEqual("one.svs", launched[0]["destination_name"])
        self.assertEqual("destination", launched[0]["staging_dir"])
        self.assertFalse(start.call_args.kwargs["deidentify"])
        self.assertEqual(10, start.call_args.kwargs["batch_size"])
        with self.client.session_transaction() as session:
            self.assertEqual("job-id", session["tq_job_id"])

    def test_transfer_route_builds_copath_file_only_when_checked(self):
        expected = self.write_copath_record()
        slides = self.catalog()
        self.client.post("/tq/review", data={"slide_id": slides[0]["id"]})
        fake_job = SimpleNamespace(id="copath-job", status="running")

        with mock.patch.object(
            app_module, "_start_tq_job", return_value=fake_job
        ) as start:
            response = self.client.post(
                "/tq/transfer",
                data={"destination_dir": "destination", "include_copath": "1"},
            )

        self.assertEqual(302, response.status_code)
        copath_path = start.call_args.kwargs["copath_path"]
        try:
            with copath_path.open("r", newline="", encoding="utf-8") as handle:
                self.assertEqual([expected], list(csv.DictReader(handle)))
            self.assertEqual(
                [], start.call_args.kwargs["missing_copath_accessions"]
            )
        finally:
            copath_path.unlink(missing_ok=True)

    def test_transfer_route_keeps_renamed_filename_when_deidentifying(self):
        slides = self.catalog()
        self.client.post("/tq/review", data={"slide_id": slides[0]["id"]})
        fake_job = SimpleNamespace(id="deidentified-job", status="running")

        with mock.patch.object(
            app_module, "_start_tq_job", return_value=fake_job
        ) as start:
            response = self.client.post(
                "/tq/transfer",
                data={
                    "destination_dir": "destination",
                    "deidentify": "1",
                    "batch_size": "50",
                },
            )

        self.assertEqual(302, response.status_code)
        launched = start.call_args.args[1]
        self.assertEqual(slides[0]["destination_name"], launched[0]["destination_name"])
        self.assertTrue(start.call_args.kwargs["deidentify"])
        self.assertEqual(50, start.call_args.kwargs["batch_size"])

    def test_resume_restarts_only_unfinished_batches_from_last_checkpoint(self):
        slides = [dict(slide) for slide in self.catalog()]
        successful = slides[0]
        failed = slides[1]
        missing = dict(failed)
        missing["id"] = "missing-result"
        missing["original_path"] = "missing.svs"
        missing["destination_name"] = "missing.svs"
        for slide in (successful, failed, missing):
            slide["staging_dir"] = "StudyA"
            slide["destination_dir"] = app_module._tq_destination_dir(
                "StudyA", slide
            )
        app_module.batch_catalog.create_transfer(
            app_module.Config.INSTANCE_DIR,
            "transfer-1",
            self.user.id,
            "StudyA",
            False,
            True,
            2,
            [[successful], [failed, missing]],
        )
        output = Path(app_module.Config.INSTANCE_DIR) / "tq_transfer_output" / "attempt-1.log"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("partial output", encoding="utf-8")
        app_module.batch_catalog.start_transfer_attempt(
            app_module.Config.INSTANCE_DIR,
            "transfer-1",
            "attempt-1",
            self.user.id,
            str(output),
        )
        app_module.batch_catalog.update_transfer_batch(
            app_module.Config.INSTANCE_DIR,
            "transfer-1",
            "attempt-1",
            1,
            "finished",
            "completed",
        )
        app_module.batch_catalog.update_transfer_batch(
            app_module.Config.INSTANCE_DIR,
            "transfer-1",
            "attempt-1",
            2,
            "deidentifying",
            "failed",
            "deidentification failed",
        )
        app_module.batch_catalog.finish_transfer_attempt(
            app_module.Config.INSTANCE_DIR,
            "transfer-1",
            "attempt-1",
            "failed",
            1,
            None,
        )
        with self.client.session_transaction() as session:
            session["tq_job_id"] = "attempt-1"

        page = self.client.get("/tq")
        self.assertIn(b"Review resume for 2 slide(s)", page.data)
        detail = self.client.get("/tq/history/transfer-1")
        self.assertIn(b"Resume unfinished batches", detail.data)
        output_response = self.client.get("/tq/jobs/attempt-1/output")
        self.assertEqual("partial output", output_response.get_json()["output"])

        other = app_module.User("other-operator", "")
        app_module.user_manager.users[other.id] = other
        self.login_as(other)
        self.assertNotIn(b"transfer-1", self.client.get("/tq/history").data)
        self.assertEqual(404, self.client.get("/tq/history/transfer-1").status_code)
        self.login_as(self.admin)
        self.assertIn(b"transfer-1", self.client.get("/tq/history").data)
        self.login_as(self.user)

        replacement = SimpleNamespace(id="retry-job", status="running")
        with mock.patch.object(
            app_module, "_start_tq_job", return_value=replacement
        ) as start:
            response = self.client.post(
                "/tq/history/transfer-1/resume",
                data={"confirm_resume": "1"},
            )

        self.assertEqual(302, response.status_code)
        retried = start.call_args.args[1]
        self.assertEqual(
            {failed["original_path"], missing["original_path"]},
            {slide["original_path"] for slide in retried},
        )
        self.assertTrue(start.call_args.kwargs["deidentify"])
        self.assertEqual(2, start.call_args.kwargs["batch_size"])
        self.assertEqual("transfer-1", start.call_args.kwargs["transfer_id"])
        resumed_batch = start.call_args.kwargs["batches"][0]
        self.assertEqual(2, resumed_batch.number)
        self.assertTrue(resumed_batch.staged)
        self.assertFalse(resumed_batch.ready)
        self.assertEqual(("attempt-1",), resumed_batch.staging_ids)
        with self.client.session_transaction() as session:
            self.assertEqual("retry-job", session["tq_job_id"])

    def test_transfer_preflight_repairs_config_and_reports_backup(self):
        slides = self.catalog()
        self.client.post("/tq/review", data={"slide_id": slides[0]["id"]})
        malformed = (
            'username = "operator"\n'
            'ftp_addr = "sftp.example"\n'
            'ftp_dir = "/transfer"\n'
            '[pusher]\n'
            r'source = "D:\transfer"' "\n"
        )
        path = self.tq_home / "config.toml"
        path.write_text(malformed, encoding="utf-8")

        with mock.patch.object(app_module.threading, "Thread"):
            response = self.client.post(
                "/tq/transfer",
                data={"destination_dir": "destination"},
                follow_redirects=True,
            )

        self.assertEqual(200, response.status_code)
        self.assertIn(b"escaping was repaired on line(s) 5", response.data)
        self.assertIn(b"Transfer started for 1 slide(s)", response.data)
        self.assertIn(
            r"source = 'D:\transfer'", path.read_text(encoding="utf-8")
        )
        backups = list(self.tq_home.glob("config.toml.bak-*"))
        self.assertEqual(1, len(backups))
        self.assertEqual(malformed, backups[0].read_text(encoding="utf-8"))

    def test_config_requires_all_connection_values(self):
        (self.tq_home / "config.toml").write_text(
            'username = "operator"\nftp_addr = ""\nftp_dir = "/transfer"\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(app_module.TQError, "ftp_addr"):
            app_module._tq_config()

    def test_config_auto_repairs_unescaped_windows_paths_with_backup(self):
        malformed = (
            'username = "operator"\n'
            'ftp_addr = "sftp.example"\n'
            'ftp_dir = "/transfer"\n'
            '[pusher]\n'
            r'source = "D:\transfer\new"' "\n"
            '[puller]\n'
            r'destination = "\\server\share"' "\n"
        )
        path = self.tq_home / "config.toml"
        path.write_text(malformed, encoding="utf-8")
        path.chmod(0o640)

        result = app_module._tq_config()

        repaired = path.read_text(encoding="utf-8")
        self.assertEqual((5, 7), result.repaired_lines)
        self.assertEqual(("source", "destination"), result.repaired_keys)
        self.assertEqual(r"D:\transfer\new", result.values["pusher"]["source"])
        self.assertEqual(r"\\server\share", result.values["puller"]["destination"])
        self.assertIn(r"source = 'D:\transfer\new'", repaired)
        self.assertIn(r"destination = '\\server\share'", repaired)
        self.assertIsNotNone(result.backup_path)
        self.assertEqual(malformed, result.backup_path.read_text(encoding="utf-8"))
        self.assertEqual(0o640, path.stat().st_mode & 0o777)
        self.assertEqual(0o640, result.backup_path.stat().st_mode & 0o777)

    def test_config_repairs_control_escape_and_apostrophe_path(self):
        contents = (
            'username = "operator"\n'
            'ftp_addr = "sftp.example"\n'
            'ftp_dir = "/transfer"\n'
            '[pusher]\n'
            r'''source = "D:\patient's\temp"''' "\n"
        )

        values, repaired, repairs = app_module._tq_parse_config(contents)

        self.assertEqual(((5, "source"),), repairs)
        self.assertEqual(r"D:\patient's\temp", values["pusher"]["source"])
        self.assertIn(r'''source = "D:\\patient's\\temp"''', repaired)

    def test_config_repairs_windows_path_with_trailing_backslash(self):
        contents = (
            'username = "operator"\n'
            'ftp_addr = "sftp.example"\n'
            'ftp_dir = "/transfer"\n'
            '[pusher]\n'
            + 'source = "D:\\transfer\\"\n'
        )

        values, repaired, repairs = app_module._tq_parse_config(contents)

        self.assertEqual(((5, "source"),), repairs)
        self.assertEqual("D:\\transfer\\", values["pusher"]["source"])
        self.assertIn("source = 'D:\\transfer\\'", repaired)

    def test_config_leaves_correct_or_ambiguous_escaping_untouched(self):
        correct = (
            'username = "operator"\n'
            'ftp_addr = "sftp.example"\n'
            'ftp_dir = "/transfer"\n'
            '[pusher]\n'
            r'source = "D:\\transfer\\new"' "\n"
        )
        path = self.tq_home / "config.toml"
        path.write_text(correct, encoding="utf-8")

        result = app_module._tq_config()

        self.assertEqual((), result.repaired_lines)
        self.assertEqual(correct, path.read_text(encoding="utf-8"))
        self.assertEqual([], list(self.tq_home.glob("config.toml.bak-*")))

        ambiguous = correct.replace(
            r'D:\\transfer\\new', r'D:\\transfer\broken'
        )
        path.write_text(ambiguous, encoding="utf-8")
        with self.assertRaisesRegex(
            app_module.TQError,
            r"line 5, column \d+.*administrator.* /tq/config",
        ):
            app_module._tq_config()
        self.assertEqual(ambiguous, path.read_text(encoding="utf-8"))
        self.assertEqual([], list(self.tq_home.glob("config.toml.bak-*")))

    def test_config_auto_repair_rejects_symlink_target(self):
        path = self.tq_home / "config.toml"
        path.unlink()
        outside = self.root / "outside-config.toml"
        malformed = (
            'username = "operator"\n'
            'ftp_addr = "sftp.example"\n'
            'ftp_dir = "/transfer"\n'
            '[pusher]\n'
            r'source = "D:\transfer"' "\n"
        )
        outside.write_text(malformed, encoding="utf-8")
        path.symlink_to(outside)

        with self.assertRaisesRegex(app_module.TQError, "symbolic link"):
            app_module._tq_config()

        self.assertEqual(malformed, outside.read_text(encoding="utf-8"))
        self.assertEqual([], list(self.tq_home.glob("config.toml.bak-*")))

    def test_config_replace_failure_keeps_original_and_removes_temporary_file(self):
        malformed = (
            'username = "operator"\n'
            'ftp_addr = "sftp.example"\n'
            'ftp_dir = "/transfer"\n'
            '[pusher]\n'
            r'source = "D:\transfer"' "\n"
        )
        path = self.tq_home / "config.toml"
        path.write_text(malformed, encoding="utf-8")

        with mock.patch.object(
            app_module.os, "replace", side_effect=OSError("replace failed")
        ):
            with self.assertRaisesRegex(app_module.TQError, "replace failed"):
                app_module._tq_config()

        self.assertEqual(malformed, path.read_text(encoding="utf-8"))
        self.assertEqual([], list(self.tq_home.glob(".config.*.toml.tmp")))
        backups = list(self.tq_home.glob("config.toml.bak-*"))
        self.assertEqual(1, len(backups))
        self.assertEqual(malformed, backups[0].read_text(encoding="utf-8"))

    def test_metadata_csv_has_one_row_per_slide_and_uploads_first(self):
        slides = [dict(slide) for slide in self.catalog()]
        other = dict(slides[0])
        other.update(
            {
                "accession": "NP25-200",
                "pid": "AAAAAB",
                "original_path": "three.svs",
                "staged_path": "staged-three.svs",
                "destination_name": "three.svs",
            }
        )
        slides.append(other)
        for slide in slides:
            slide["staging_dir"] = "StudyA"
            slide["destination_dir"] = app_module._tq_destination_dir(
                "StudyA", slide
            )

        metadata_path = app_module._tq_write_metadata_csv(slides)
        manifest_path = app_module._tq_write_manifest(slides, metadata_path)
        try:
            with metadata_path.open("r", newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(list(app_module.ACCESSION_METADATA_FIELDS), reader.fieldnames)
                rows = list(reader)
                self.assertEqual(len(slides), len(rows))
                self.assertEqual(["2", "2", "1"],
                                 [row["accession_slide_count"] for row in rows])
                self.assertEqual(["one.svs", "two.svs", "three.svs"],
                                 [row["original_filename"] for row in rows])
                self.assertEqual([slide["destination_name"] for slide in slides],
                                 [row["destination_name"] for row in rows])
            with manifest_path.open("r", newline="", encoding="utf-8") as handle:
                manifest = list(csv.DictReader(handle))
            self.assertEqual(len(slides) + 1, len(manifest))
            self.assertEqual(
                {
                    "original_path": str(metadata_path),
                    "destination_dir": "StudyA",
                    "destination_name": "metadata.csv",
                },
                manifest[0],
            )
            self.assertEqual(
                [
                    slide.get("staged_path", slide["original_path"])
                    for slide in slides
                ],
                [row["original_path"] for row in manifest[1:]],
            )
        finally:
            metadata_path.unlink(missing_ok=True)
            manifest_path.unlink(missing_ok=True)

    def test_transfer_metadata_matches_accession_export(self):
        slides = [dict(slide) for slide in self.catalog()]
        key = renaming.accession_key(slides[0]["accession"])
        metadata_path = app_module._tq_write_metadata_csv(slides)
        try:
            export = self.client.post(
                "/accessions/export/metadata", json={"accession_keys": [key]}
            )
            self.assertEqual(200, export.status_code)
            self.assertEqual(export.data, metadata_path.read_bytes())
        finally:
            metadata_path.unlink(missing_ok=True)

    def test_metadata_csv_rejects_missing_slide_fields(self):
        slides = [dict(slide) for slide in self.catalog()]
        slides[1]["organ"] = ""
        metadata_dir = Path(app_module.Config.INSTANCE_DIR) / "tq_manifests"

        with self.assertRaisesRegex(app_module.TQError, "PID, organ, and filename"):
            app_module._tq_write_metadata_csv(slides)

        self.assertEqual([], list(metadata_dir.glob("metadata-*.csv")))

    def test_copath_csv_exports_full_unique_rows_and_reports_missing(self):
        expected = self.write_copath_record()
        slides = [dict(slide) for slide in self.catalog()]
        missing_slide = dict(slides[0])
        missing_slide.update({"accession": "NP25-200", "original_path": "three.svs"})
        slides.append(missing_slide)

        copath_path, missing = app_module._tq_write_copath_csv(slides)
        try:
            with copath_path.open("r", newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                rows = list(reader)
            self.assertEqual(list(renaming.COPATH_FIELDS), reader.fieldnames)
            self.assertEqual([expected], rows)
            self.assertEqual(["NP25-200"], missing)
        finally:
            copath_path.unlink(missing_ok=True)

    def test_copath_csv_is_header_only_when_all_records_are_missing(self):
        copath_path, missing = app_module._tq_write_copath_csv(self.catalog())
        try:
            with copath_path.open("r", newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual([], list(reader))
                self.assertEqual(list(renaming.COPATH_FIELDS), reader.fieldnames)
            self.assertEqual(["NP25-100"], missing)
        finally:
            copath_path.unlink(missing_ok=True)

    def test_copath_export_rejects_conflicting_batch_records(self):
        first = self.write_copath_record()
        slides = [dict(self.catalog()[0])]
        other_batch = self.batch_base / "SS12798" / "2026-07-21"
        second = dict(first, report="Different diagnosis text")
        write_csv(
            other_batch / "pending_CoPath_data.csv",
            renaming.COPATH_FIELDS,
            [second],
        )
        other_slide = dict(slides[0], batch_root=str(other_batch))

        with self.assertRaisesRegex(app_module.TQError, "Conflicting CoPath"):
            app_module._tq_write_copath_csv([slides[0], other_slide])

        manifest_dir = Path(app_module.Config.INSTANCE_DIR) / "tq_manifests"
        self.assertEqual([], list(manifest_dir.glob("copath-*.csv")))

    def test_manifest_uploads_optional_copath_csv_before_slides(self):
        self.write_copath_record()
        slides = [dict(slide) for slide in self.catalog()]
        for slide in slides:
            slide["staging_dir"] = "StudyA"
            slide["destination_dir"] = app_module._tq_destination_dir(
                "StudyA", slide
            )
        metadata_path = app_module._tq_write_metadata_csv(slides)
        copath_path, _ = app_module._tq_write_copath_csv(slides)
        manifest_path = app_module._tq_write_manifest(
            slides, metadata_path, copath_path
        )
        try:
            with manifest_path.open("r", newline="", encoding="utf-8") as handle:
                manifest = list(csv.DictReader(handle))
            self.assertEqual("metadata.csv", manifest[0]["destination_name"])
            self.assertEqual(
                {
                    "original_path": str(copath_path),
                    "destination_dir": "StudyA",
                    "destination_name": "copath_data.csv",
                },
                manifest[1],
            )
            self.assertEqual(len(slides) + 2, len(manifest))
        finally:
            metadata_path.unlink(missing_ok=True)
            copath_path.unlink(missing_ok=True)
            manifest_path.unlink(missing_ok=True)

    def test_upload_includes_transfer_csvs_in_first_batch_only(self):
        slides = [dict(slide) for slide in self.catalog()]
        for slide in slides:
            slide["staging_dir"] = "StudyA"
            slide["destination_dir"] = app_module._tq_destination_dir(
                "StudyA", slide
            )
        batches = [
            app_module.TQBatch(index, [slide])
            for index, slide in enumerate(slides, start=1)
        ]
        job = app_module.TQJob(
            "metadata-once", self.user.id, None, slides, slides, batches=batches
        )
        job.metadata_path = self.root / "metadata.csv"
        job.copath_path = self.root / "copath.csv"
        manifest_path = self.root / "manifest.csv"

        with (
            mock.patch.object(
                app_module, "_tq_write_manifest", return_value=manifest_path
            ) as write_manifest,
            mock.patch.object(
                app_module, "_tq_start_process", return_value=FakeProcess()
            ),
            mock.patch.object(app_module, "_tq_stream_process_output"),
            mock.patch.object(app_module, "_tq_read_pusher_results"),
        ):
            for batch in batches:
                app_module._tq_upload_batch(job, batch)

        self.assertEqual(job.metadata_path, write_manifest.call_args_list[0].args[1])
        self.assertEqual(job.copath_path, write_manifest.call_args_list[0].args[2])
        self.assertIsNone(write_manifest.call_args_list[1].args[1])
        self.assertIsNone(write_manifest.call_args_list[1].args[2])

    def test_failed_upload_cleans_metadata_and_manifest(self):
        slide = dict(self.catalog()[0])
        slide["staging_dir"] = "StudyA"
        slide["destination_dir"] = app_module._tq_destination_dir(
            "StudyA", slide
        )
        job = app_module.TQJob(
            "upload-failure", self.user.id, None, [slide], [slide]
        )
        job.metadata_path = app_module._tq_write_metadata_csv(job.slides)
        job.manifest_path = app_module._tq_write_manifest(
            job.slides, job.metadata_path
        )
        job.copath_path = app_module._tq_temporary_csv("copath-")
        job.process = FakeProcess(return_code=1)

        app_module._read_tq_output(job)

        self.assertEqual("failed", job.status)
        self.assertFalse(job.metadata_path.exists())
        self.assertFalse(job.manifest_path.exists())
        self.assertFalse(job.copath_path.exists())

    def test_jsonl_results_ignore_old_rows_and_keep_processing_after_failure(self):
        slides = [dict(slide) for slide in self.catalog()]
        for index, slide in enumerate(slides):
            slide["destination_dir"] = app_module._tq_destination_dir(
                "StudyA", slide
            )
            staged_path = self.root / "image_staging" / f"slide-{index}.svs"
            staged_path.parent.mkdir(parents=True, exist_ok=True)
            staged_path.write_bytes(b"staged")
            slide["staged_path"] = str(staged_path)

        self.write_tq_result(slides[0]["staged_path"])
        job = app_module.TQJob(
            "mixed-results",
            self.user.id,
            FakeProcess(b"Human-readable output only\n", return_code=1),
            slides,
            slides,
        )
        job.tq_log_offsets = app_module._tq_snapshot_pusher_logs()
        self.write_tq_result(slides[0]["staged_path"], "ERR: missing local file")
        self.write_tq_result(slides[1]["staged_path"])

        app_module._read_tq_output(job)

        self.assertFalse(job.results[slides[0]["original_path"]]["success"])
        self.assertTrue(job.results[slides[1]["original_path"]]["success"])
        self.assertEqual("failed", job.status)
        self.assertTrue(all(Path(slide["staged_path"]).exists() for slide in slides))

    def run_result_job(self, slide, all_slides):
        slide = dict(slide)
        slide["destination_dir"] = app_module._tq_destination_dir(
            "destination", slide
        )
        manifest = self.root / f"{slide['id']}.csv"
        manifest.write_text("manifest\n", encoding="utf-8")
        job = app_module.TQJob(
            slide["id"],
            self.user.id,
            FakeProcess(b"Uploaded slide\n"),
            [slide],
            all_slides,
            manifest,
        )
        job.tq_log_offsets = app_module._tq_snapshot_pusher_logs()
        self.write_tq_result(slide["original_path"])
        with app_module._tq_state_lock:
            app_module._tq_jobs[job.id] = job
            app_module._tq_active_job_id = job.id
        app_module._read_tq_output(job)
        return job

    def test_logs_pid_and_updates_sdl_only_after_all_slides_succeed(self):
        slides = self.catalog()

        first_job = self.run_result_job(slides[0], slides)
        with first_job.log_path.open("r", newline="", encoding="utf-8") as handle:
            first_log = list(csv.DictReader(handle))
            self.assertEqual(list(app_module.TQ_LOG_FIELDS), list(first_log[0]))
            self.assertEqual("AAAAAA", first_log[0]["pid"])
            self.assertEqual("SUCCESS", first_log[0]["status"])
        workbook = load_workbook(self.sdl_path)
        worksheet = workbook[app_module.Config.SDL_SHEET_NAME]
        columns = app_module._sdl_header_columns(worksheet)
        self.assertFalse(
            worksheet.cell(
                row=2, column=columns["Pushed to SFTP Server"]
            ).value
        )
        workbook.close()

        second_job = self.run_result_job(slides[1], slides)

        self.assertEqual("succeeded", second_job.status)
        workbook = load_workbook(self.sdl_path)
        worksheet = workbook[app_module.Config.SDL_SHEET_NAME]
        columns = app_module._sdl_header_columns(worksheet)
        self.assertTrue(
            worksheet.cell(
                row=2, column=columns["Pushed to SFTP Server"]
            ).value
        )
        workbook.close()

    def test_batches_cover_each_slide_once_without_index_arithmetic(self):
        slides = [{"id": str(index)} for index in range(23)]

        for batch_size, expected_sizes in (
            (1, [1] * 23),
            (10, [10, 10, 3]),
            (50, [23]),
        ):
            batches = app_module._tq_batches(slides, batch_size)
            self.assertEqual(expected_sizes, [len(batch.slides) for batch in batches])
            self.assertEqual(
                slides,
                [slide for batch in batches for slide in batch.slides],
            )
            self.assertEqual(
                list(range(1, len(batches) + 1)),
                [batch.number for batch in batches],
            )

    def test_pipeline_overlaps_stages_and_passes_same_batch_objects(self):
        slides = [{"original_path": f"slide-{index}.svs"} for index in range(4)]
        batches = [
            app_module.TQBatch(index + 1, [slide])
            for index, slide in enumerate(slides)
        ]
        job = app_module.TQJob(
            "pipeline-job",
            self.user.id,
            None,
            slides,
            slides,
            deidentify=True,
            batch_size=1,
            batches=batches,
        )
        next_staged = app_module.threading.Event()
        next_deidentified = app_module.threading.Event()
        overlap = {}
        seen = {"stage": [], "deidentify": [], "upload": []}

        def stage(_job, batch):
            seen["stage"].append(id(batch))
            if batch.number == 2:
                next_staged.set()

        def deidentify(_job, batch):
            seen["deidentify"].append(id(batch))
            if batch.number == 1:
                overlap["staging_overlaps"] = next_staged.wait(1)
            if batch.number == 2:
                next_deidentified.set()

        def upload(_job, batch):
            seen["upload"].append(id(batch))
            if batch.number == 1:
                overlap["deidentification_overlaps"] = next_deidentified.wait(1)

        with (
            mock.patch.object(app_module, "_tq_write_metadata_csv", return_value=self.root / "metadata.csv"),
            mock.patch.object(app_module, "_tq_download_slides", side_effect=stage),
            mock.patch.object(app_module, "_tq_deidentify_slides", side_effect=deidentify),
            mock.patch.object(app_module, "_tq_upload_batch", side_effect=upload),
            mock.patch.object(app_module, "_tq_finalize_pipeline"),
        ):
            app_module._run_tq_job(job)

        identities = [id(batch) for batch in batches]
        self.assertEqual(identities, seen["stage"])
        self.assertEqual(identities, seen["deidentify"])
        self.assertEqual(identities, seen["upload"])
        self.assertTrue(overlap["staging_overlaps"])
        self.assertTrue(overlap["deidentification_overlaps"])

    def test_locked_history_does_not_pause_transfer_and_coalesces_checkpoints(self):
        slides = [dict(slide) for slide in self.catalog()]
        for slide in slides:
            slide["staging_dir"] = "StudyA"
            slide["destination_dir"] = app_module._tq_destination_dir("StudyA", slide)
        batches = [app_module.TQBatch(index, [slide]) for index, slide in enumerate(slides, 1)]
        job = app_module.TQJob(
            "locked-attempt", self.user.id, None, slides, slides,
            batches=batches, transfer_id="locked-transfer",
            output_path=self.root / "attempt.log",
        )
        job.new_transfer = True
        job.catalog_batches = [[dict(slide)] for slide in slides]
        unlocked = threading.Event()
        attempted = threading.Event()
        original_create = app_module.batch_catalog.create_transfer
        saved = []
        original_update = app_module.batch_catalog.update_transfer_batch

        def create_when_unlocked(*args, **kwargs):
            attempted.set()
            if not unlocked.is_set():
                raise sqlite3.OperationalError("database is locked")
            return original_create(*args, **kwargs)

        def save_checkpoint(*args, **kwargs):
            saved.append((args[3], args[4], args[5]))
            return original_update(*args, **kwargs)

        def upload(_job, batch):
            for slide in batch.slides:
                _job.results[slide["original_path"]] = {"success": True, "error": ""}

        with app_module._tq_state_lock:
            app_module._tq_jobs[job.id] = job
        try:
            with (
                mock.patch.object(app_module.batch_catalog, "create_transfer", side_effect=create_when_unlocked),
                mock.patch.object(app_module.batch_catalog, "update_transfer_batch", side_effect=save_checkpoint),
                mock.patch.object(app_module, "_tq_write_metadata_csv", return_value=self.root / "metadata.csv"),
                mock.patch.object(app_module, "_tq_download_slides"),
                mock.patch.object(app_module, "_tq_deidentify_slides"),
                mock.patch.object(app_module, "_tq_upload_batch", side_effect=upload),
                mock.patch.object(app_module, "_tq_write_transfer_log", return_value=self.root / "log.csv"),
                mock.patch.object(app_module, "_tq_update_sdl_push_status", return_value=0),
            ):
                app_module._run_tq_job(job)
                self.assertTrue(attempted.wait(1))
                self.assertEqual("succeeded", job.status)
                self.assertTrue(job.history_pending)
                self.assertFalse(job.result_errors)
                self.assertIsNone(app_module.batch_catalog.get_transfer(
                    app_module.Config.INSTANCE_DIR, job.transfer_id
                ))
                response = self.client.get(f"/tq/jobs/{job.id}/output")
                self.assertEqual("saving_history", response.get_json()["status"])
                with self.client.session_transaction() as session:
                    session["tq_job_id"] = job.id
                with mock.patch.object(
                    app_module.batch_catalog, "get_metadata",
                    side_effect=AssertionError("page read locked catalog"),
                ):
                    page = self.client.get("/tq")
                self.assertIn(b"Transfer finished; saving history", page.data)

                unlocked.set()
                deadline = time.monotonic() + 4
                while job.history_pending and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(job.history_pending)
                self.assertEqual("succeeded", app_module.batch_catalog.get_transfer(
                    app_module.Config.INSTANCE_DIR, job.transfer_id
                )["status"])
                self.assertEqual(
                    [(1, "finished", "completed"), (2, "finished", "completed")],
                    saved,
                )
        finally:
            unlocked.set()
            with app_module._tq_state_lock:
                app_module._tq_jobs.pop(job.id, None)

    def test_stop_during_history_lock_is_saved_after_unlock(self):
        slide = dict(self.catalog()[0])
        slide["staging_dir"] = "StudyA"
        slide["destination_dir"] = app_module._tq_destination_dir("StudyA", slide)
        job = app_module.TQJob(
            "stopped-attempt", self.user.id, None, [slide], [slide],
            batches=[app_module.TQBatch(1, [slide])],
            transfer_id="stopped-transfer", output_path=self.root / "attempt.log",
        )
        job.new_transfer = True
        job.catalog_batches = [[dict(slide)]]
        job.cancel_requested.set()
        unlocked = threading.Event()
        original_create = app_module.batch_catalog.create_transfer

        def create_when_unlocked(*args, **kwargs):
            if not unlocked.is_set():
                raise sqlite3.OperationalError("database is locked")
            return original_create(*args, **kwargs)

        try:
            with (
                mock.patch.object(app_module.batch_catalog, "create_transfer", side_effect=create_when_unlocked),
                mock.patch.object(app_module, "_tq_write_metadata_csv", return_value=self.root / "metadata.csv"),
                mock.patch.object(app_module, "_tq_write_transfer_log", return_value=self.root / "log.csv"),
                mock.patch.object(app_module, "_tq_update_sdl_push_status", return_value=0),
            ):
                app_module._run_tq_job(job)
                self.assertEqual("interrupted", job.status)
                self.assertTrue(job.history_pending)
                unlocked.set()
                deadline = time.monotonic() + 4
                while job.history_pending and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(job.history_pending)
                self.assertEqual("interrupted", app_module.batch_catalog.get_transfer(
                    app_module.Config.INSTANCE_DIR, job.transfer_id
                )["status"])
        finally:
            unlocked.set()

    def test_resume_after_download_reuses_staged_files_for_deidentification(self):
        slide = dict(self.catalog()[0])
        slide["staging_dir"] = "StudyA"
        initial_batch = app_module.TQBatch(1, [slide])
        app_module._tq_prepare_job_batches("attempt-1", [initial_batch])
        Path(slide["staged_path"]).parent.mkdir(parents=True)
        Path(slide["staged_path"]).write_bytes(b"staged slide")

        resumed_slide = dict(self.catalog()[0])
        resumed_slide["staging_dir"] = "StudyA"
        resumed_batch = app_module.TQBatch(
            1,
            [resumed_slide],
            staged=True,
            staging_ids=("attempt-1",),
        )
        app_module._tq_prepare_job_batches("attempt-2", [resumed_batch])
        job = app_module.TQJob(
            "attempt-2",
            self.user.id,
            None,
            [resumed_slide],
            [resumed_slide],
            batches=[resumed_batch],
        )

        with (
            mock.patch.object(
                app_module,
                "_tq_write_metadata_csv",
                return_value=self.root / "metadata.csv",
            ),
            mock.patch.object(app_module, "_tq_download_slides") as download,
            mock.patch.object(app_module, "_tq_deidentify_slides") as deidentify,
            mock.patch.object(app_module, "_tq_upload_batch") as upload,
            mock.patch.object(app_module, "_tq_finalize_pipeline"),
        ):
            app_module._run_tq_job(job)

        self.assertEqual(slide["staged_path"], resumed_slide["staged_path"])
        download.assert_not_called()
        deidentify.assert_called_once_with(job, resumed_batch)
        upload.assert_called_once_with(job, resumed_batch)

    def test_failed_batch_does_not_stop_later_batch(self):
        slides = [{"original_path": f"slide-{index}.svs"} for index in range(2)]
        batches = [
            app_module.TQBatch(index + 1, [slide])
            for index, slide in enumerate(slides)
        ]
        job = app_module.TQJob(
            "failure-job",
            self.user.id,
            None,
            slides,
            slides,
            deidentify=False,
            batch_size=1,
            batches=batches,
        )
        uploaded = []

        def stage(_job, batch):
            if batch.number == 1:
                raise app_module.TQError("copy failed")

        def upload(_job, batch):
            uploaded.append(batch.number)
            _job.results[batch.slides[0]["original_path"]] = {
                "success": True,
                "error": "",
            }

        with (
            mock.patch.object(app_module, "_tq_write_metadata_csv", return_value=self.root / "metadata.csv"),
            mock.patch.object(app_module, "_tq_download_slides", side_effect=stage),
            mock.patch.object(app_module, "_tq_deidentify_slides") as deidentify,
            mock.patch.object(app_module, "_tq_upload_batch", side_effect=upload),
            mock.patch.object(app_module, "_tq_finalize_pipeline"),
        ):
            app_module._run_tq_job(job)

        self.assertEqual([2], uploaded)
        self.assertIn(slides[0]["original_path"], job.result_errors)
        deidentify.assert_not_called()

    def test_cancelled_pipeline_does_not_start_later_stages(self):
        slides = [{"original_path": f"slide-{index}.svs"} for index in range(2)]
        job = app_module.TQJob(
            "cancelled-job",
            self.user.id,
            None,
            slides,
            slides,
            batches=[
                app_module.TQBatch(index + 1, [slide])
                for index, slide in enumerate(slides)
            ],
        )

        def cancel(_job, _batch):
            _job.cancel_requested.set()

        with (
            mock.patch.object(app_module, "_tq_write_metadata_csv", return_value=self.root / "metadata.csv"),
            mock.patch.object(app_module, "_tq_download_slides", side_effect=cancel) as stage,
            mock.patch.object(app_module, "_tq_deidentify_slides") as deidentify,
            mock.patch.object(app_module, "_tq_upload_batch") as upload,
            mock.patch.object(app_module, "_tq_finalize_pipeline"),
        ):
            app_module._run_tq_job(job)

        self.assertEqual(1, stage.call_count)
        deidentify.assert_not_called()
        upload.assert_not_called()

    def test_no_deidentification_preserves_staged_bytes(self):
        source = self.root / "gt450" / "original patient name.svs"
        source.parent.mkdir()
        source.write_bytes(b"slide pixels and embedded associated images")
        slide = dict(self.catalog()[0])
        slide.update(
            {
                "original_path": str(source),
                "destination_name": source.name,
                "destination_dir": "StudyA/BRAIN/AAAAAA",
                "staging_dir": "StudyA",
            }
        )
        app_module._tq_prepare_staging_paths([slide])
        batch = app_module.TQBatch(1, [slide])
        job = app_module.TQJob(
            "unchanged-job",
            self.user.id,
            None,
            [slide],
            [slide],
            deidentify=False,
            batches=[batch],
        )
        captured = {}

        def upload(_job, uploaded_batch):
            staged = Path(uploaded_batch.slides[0]["staged_path"])
            captured["name"] = staged.name
            captured["bytes"] = staged.read_bytes()
            _job.results[str(source)] = {"success": True, "error": ""}

        with (
            mock.patch.object(app_module, "_tq_write_metadata_csv", return_value=self.root / "metadata.csv"),
            mock.patch.object(app_module, "_tq_deidentify_slides") as deidentify,
            mock.patch.object(app_module, "_tq_upload_batch", side_effect=upload),
            mock.patch.object(app_module, "_tq_finalize_pipeline"),
        ):
            app_module._run_tq_job(job)

        self.assertEqual(source.name, captured["name"])
        self.assertEqual(source.read_bytes(), captured["bytes"])
        deidentify.assert_not_called()

    def test_launcher_schedules_staging_worker(self):
        slides = self.catalog()
        selected = [dict(slides[0])]
        selected[0]["destination_dir"] = app_module._tq_destination_dir(
            "destination", selected[0]
        )
        selected[0]["staging_dir"] = "destination"
        reader = mock.Mock()
        with (
            mock.patch.object(app_module.threading, "Thread", return_value=reader) as thread,
            mock.patch.object(app_module.batch_catalog, "create_transfer") as create_transfer,
            mock.patch.object(app_module.batch_catalog, "start_transfer_attempt") as start_attempt,
        ):
            job = app_module._start_tq_job(self.user.id, selected, slides)

        self.assertEqual(
            str(
                Path(app_module.Config.IMAGE_STAGING_ROOT)
                / "destination"
                / f"transfer-{job.id}"
                / "batch-0001"
                / "slide-0001"
                / selected[0]["destination_name"]
            ),
            selected[0]["staged_path"],
        )
        self.assertEqual("running", job.status)
        self.assertIs(app_module._run_tq_job, thread.call_args.kwargs["target"])
        self.assertEqual((job,), thread.call_args.kwargs["args"])
        reader.start.assert_called_once_with()
        create_transfer.assert_not_called()
        start_attempt.assert_not_called()

    def test_worker_stages_deidentifies_then_uploads_and_cleans_success(self):
        slide = dict(self.catalog()[0])
        source = self.root / "gt450" / "source.svs"
        source.parent.mkdir()
        source.write_bytes(b"identifiable-slide")
        source.chmod(0o444)
        slide["original_path"] = str(source)
        slide["destination_dir"] = app_module._tq_destination_dir(
            "StudyA", slide
        )
        slide["staging_dir"] = "StudyA"
        app_module._tq_prepare_staging_paths([slide])
        job = app_module.TQJob(
            "stage-success", self.user.id, None, [slide], [slide]
        )
        captured = {}

        def launch(command, **kwargs):
            self.assertNotIn("shell", kwargs)
            self.assertNotIn("cwd", kwargs)
            if "deidentify_anonymize.py" in command[2]:
                staging_directory = Path(command[3])
                staged_path = str(next(staging_directory.glob("*.svs")))
                self.assertEqual(
                    b"identifiable-slide", Path(staged_path).read_bytes()
                )
                Path(staged_path).write_bytes(b"deidentified-slide")
                output_log = Path(command[command.index("--output-log") + 1])
                write_csv(
                    output_log,
                    ["original_path", "anonymized_path", "status"],
                    [
                        {
                            "original_path": staged_path,
                            "anonymized_path": staged_path,
                            "status": "SUCCESS",
                        }
                    ],
                )
                return FakeProcess(
                    b"Processing renamed slide\nAnonymization process completed.\n"
                )

            self.assertEqual(["tq", "pusher", "--paths"], command[:3])
            with Path(command[3]).open("r", newline="", encoding="utf-8") as handle:
                captured["manifest"] = list(csv.DictReader(handle))
            metadata_row = captured["manifest"][0]
            self.assertEqual("StudyA", metadata_row["destination_dir"])
            self.assertEqual("metadata.csv", metadata_row["destination_name"])
            with Path(metadata_row["original_path"]).open(
                "r", newline="", encoding="utf-8"
            ) as handle:
                captured["metadata"] = list(csv.DictReader(handle))
            staged_path = captured["manifest"][1]["original_path"]
            self.assertEqual(b"deidentified-slide", Path(staged_path).read_bytes())
            self.write_tq_result(staged_path)
            return FakeProcess(b"Uploaded slide\n")

        with mock.patch.object(app_module.subprocess, "Popen", side_effect=launch):
            app_module._run_tq_job(job)

        manifest_row = captured["manifest"][1]
        self.assertEqual(slide["staged_path"], manifest_row["original_path"])
        self.assertEqual("StudyA/BRAIN/AAAAAA", manifest_row["destination_dir"])
        self.assertEqual(1, len(captured["metadata"]))
        self.assertEqual("NP25-100", captured["metadata"][0]["accession"])
        self.assertEqual("1", captured["metadata"][0]["accession_slide_count"])
        self.assertEqual(slide["destination_name"],
                         captured["metadata"][0]["destination_name"])
        self.assertEqual("succeeded", job.status)
        self.assertTrue(Path(slide["staged_path"]).exists())
        self.assertFalse(job.metadata_path.exists())
        self.assertFalse(job.manifest_path.exists())
        output_markers = [
            "Downloaded D:\\image_staging",
            "Starting deidentify_anonymize.py",
            "Processing renamed slide",
            "deidentify_anonymize.py completed successfully",
            "Starting TQ upload",
        ]
        positions = [job.output.index(marker) for marker in output_markers]
        self.assertEqual(sorted(positions), positions)
        with job.log_path.open("r", newline="", encoding="utf-8") as handle:
            log_row = next(csv.DictReader(handle))
        self.assertEqual(str(source), log_row["original_path"])
        self.assertEqual("SUCCESS", log_row["status"])

    def test_deidentification_failure_prevents_every_upload_and_keeps_staging(self):
        slides = [dict(slide) for slide in self.catalog()]
        for index, slide in enumerate(slides, start=1):
            source = self.root / "gt450" / f"source-{index}.svs"
            source.parent.mkdir(exist_ok=True)
            source.write_bytes(f"slide-{index}".encode())
            slide["original_path"] = str(source)
            slide["destination_dir"] = app_module._tq_destination_dir(
                "StudyA", slide
            )
            slide["staging_dir"] = "StudyA"
        app_module._tq_prepare_staging_paths(slides)
        job = app_module.TQJob(
            "stage-failure", self.user.id, None, slides, slides
        )

        def fail_deidentification(command, **kwargs):
            self.assertIn("deidentify_anonymize.py", command[2])
            output_log = Path(command[command.index("--output-log") + 1])
            write_csv(
                output_log,
                ["original_path", "anonymized_path", "status"],
                [
                    {
                        "original_path": slides[1]["staged_path"],
                        "anonymized_path": slides[1]["staged_path"],
                        "status": "FAILURE",
                    }
                ],
            )
            return FakeProcess(b"Processing failed slide\n", return_code=1)

        with mock.patch.object(
            app_module.subprocess, "Popen", side_effect=fail_deidentification
        ) as popen:
            app_module._run_tq_job(job)

        self.assertEqual("failed", job.status)
        self.assertEqual(1, popen.call_count)
        self.assertTrue(Path(slides[0]["staged_path"]).exists())
        self.assertTrue(Path(slides[1]["staged_path"]).exists())
        self.assertIn("deidentify_anonymize.py exited with code 1", job.output)
        self.assertIsNotNone(job.log_path)

    def test_staging_rejects_duplicate_and_unsafe_destinations(self):
        slides = [dict(slide) for slide in self.catalog()]
        for slide in slides:
            slide["destination_dir"] = "StudyA/BRAIN/AAAAAA"
            slide["staging_dir"] = "StudyA"
            slide["destination_name"] = "same.svs"
        with self.assertRaisesRegex(app_module.TQError, "Duplicate"):
            app_module._tq_prepare_staging_paths(slides)

        slides[0]["staging_dir"] = "../outside"
        with self.assertRaisesRegex(app_module.TQError, "cannot be used"):
            app_module._tq_staging_path(slides[0])

    def test_job_batch_keeps_same_original_basename_without_local_collision(self):
        slides = [dict(slide) for slide in self.catalog()]
        for index, slide in enumerate(slides):
            slide.update(
                {
                    "destination_name": "original.svs",
                    "destination_dir": f"StudyA/BRAIN/PID{index}",
                    "staging_dir": "StudyA",
                }
            )
        batch = app_module.TQBatch(1, slides)

        app_module._tq_validate_destinations(slides)
        app_module._tq_prepare_job_batches("job-id", [batch])

        paths = [Path(slide["staged_path"]) for slide in slides]
        self.assertEqual(["original.svs", "original.svs"], [path.name for path in paths])
        self.assertNotEqual(paths[0], paths[1])

        slides[1]["destination_dir"] = slides[0]["destination_dir"]
        with self.assertRaisesRegex(app_module.TQError, "same remote destination"):
            app_module._tq_validate_destinations(slides)

    def test_log_browser_rejects_symlink_escape(self):
        outside = self.root / "outside.log"
        outside.write_text("secret", encoding="utf-8")
        (self.tq_home / "escape.log").symlink_to(outside)

        response = self.client.get("/tq/logs?file=escape.log")

        self.assertEqual(200, response.status_code)
        self.assertIn(b"Symbolic links cannot be opened", response.data)
        self.assertNotIn(b"secret", response.data)

    def test_log_browser_starts_with_folders_and_drills_into_files(self):
        log_file = self.tq_home / "logs" / "2026-07-24" / "transfer.log"
        log_file.parent.mkdir(parents=True)
        log_file.write_text("transfer complete", encoding="utf-8")
        loose_file = self.tq_home / "loose.log"
        loose_file.write_text("not shown at root", encoding="utf-8")

        root_response = self.client.get("/tq/logs")
        logs_response = self.client.get("/tq/logs?path=logs")
        date_response = self.client.get("/tq/logs?path=logs/2026-07-24")
        file_response = self.client.get(
            "/tq/logs?path=logs/2026-07-24&file=logs/2026-07-24/transfer.log"
        )

        self.assertEqual(200, root_response.status_code)
        self.assertIn(b"Log folders", root_response.data)
        self.assertIn(b"logs", root_response.data)
        self.assertNotIn(b"loose.log", root_response.data)
        self.assertIn(b"2026-07-24", logs_response.data)
        self.assertIn(b"transfer.log", date_response.data)
        self.assertIn(b"transfer complete", file_response.data)
        self.assertNotIn(b"Edit Config", root_response.data)

        transfer_response = self.client.get("/tq")
        self.assertNotIn(b"Edit Config", transfer_response.data)

        self.login_as(self.admin)
        admin_response = self.client.get("/tq/logs")
        self.assertIn(b"Edit Config", admin_response.data)
        admin_transfer_response = self.client.get("/tq")
        self.assertIn(b"Edit Config", admin_transfer_response.data)

    def test_config_editor_rejects_non_admin_without_changing_file(self):
        original = (self.tq_home / "config.toml").read_text(encoding="utf-8")

        get_response = self.client.get("/tq/config")
        post_response = self.client.post(
            "/tq/config", data={"config_text": 'username = "attacker"\n'}
        )

        self.assertEqual(403, get_response.status_code)
        self.assertEqual(403, post_response.status_code)
        self.assertEqual(
            original,
            (self.tq_home / "config.toml").read_text(encoding="utf-8"),
        )

    def test_config_editor_validates_and_atomically_saves_toml(self):
        self.login_as(self.admin)
        valid = (
            'username = "new-user"\n'
            'ftp_addr = "new.example"\n'
            'ftp_dir = "/new-transfer"\n'
        )

        response = self.client.post(
            "/tq/config", data={"config_text": valid}, follow_redirects=True
        )

        self.assertEqual(200, response.status_code)
        self.assertIn(b"saved successfully", response.data)
        self.assertEqual(
            valid,
            (self.tq_home / "config.toml").read_text(encoding="utf-8"),
        )

        invalid_response = self.client.post(
            "/tq/config", data={"config_text": 'username = "unterminated'}
        )

        self.assertEqual(200, invalid_response.status_code)
        self.assertIn(b"not valid TOML", invalid_response.data)
        self.assertEqual(
            valid,
            (self.tq_home / "config.toml").read_text(encoding="utf-8"),
        )

    def test_config_editor_repairs_windows_path_and_reports_backup(self):
        self.login_as(self.admin)
        original = (self.tq_home / "config.toml").read_text(encoding="utf-8")
        malformed = (
            'username = "operator"\n'
            'ftp_addr = "sftp.example"\n'
            'ftp_dir = "/transfer"\n'
            '[pusher]\n'
            r'source = "D:\transfer"' "\n"
        )

        response = self.client.post(
            "/tq/config",
            data={"config_text": malformed},
            follow_redirects=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertIn(b"escaping was repaired on line(s) 5", response.data)
        self.assertIn(
            r"source = 'D:\transfer'",
            (self.tq_home / "config.toml").read_text(encoding="utf-8"),
        )
        backups = list(self.tq_home.glob("config.toml.bak-*"))
        self.assertEqual(1, len(backups))
        self.assertEqual(original, backups[0].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
