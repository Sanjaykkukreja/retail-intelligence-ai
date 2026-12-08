"""The ready-built demo download: unpacks only the expected parts, replaces nothing when it fails."""
import tarfile

from retail_intel.platform import demo_reset


def _bundle(tmp_path, with_db=True, extra=None):
    src = tmp_path / "b"
    (src / "source" / "billing").mkdir(parents=True)
    (src / "source" / "billing" / "billing_invoices.csv").write_text("invoice_id,channel\n1,website\n")
    (src / "truth").mkdir()
    (src / "truth" / "ground_truth.json").write_text("{}")
    if with_db:
        (src / "glowbasket.db").write_bytes(b"db")
    if extra:
        (src / extra).write_text("x")
    arc = tmp_path / "bundle.tar.xz"
    with tarfile.open(arc, "w:xz") as t:
        for p in ("source", "truth", "glowbasket.db", extra):
            if p and (src / p).exists():
                t.add(src / p, arcname=p)
    return arc.as_uri()


def test_bundle_unpacks_into_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("RI_DEMO_BUNDLE_URL", _bundle(tmp_path, extra="evil.sh"))
    data = tmp_path / "data"
    (data / "source").mkdir(parents=True)
    (data / "source" / "old.csv").write_text("old")
    assert demo_reset.fetch_bundle(data) == ""
    assert (data / "glowbasket.db").read_bytes() == b"db"
    assert demo_reset.is_current_scale(data / "source")
    assert not (data / "source" / "old.csv").exists()            # old files replaced, not mixed
    assert not (data / "evil.sh").exists()                       # only the expected parts are unpacked
    assert [p.name for p in data.iterdir() if p.name.startswith("bundle_")] == []   # temp folder cleaned up


def test_failed_download_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("RI_DEMO_BUNDLE_URL", (tmp_path / "missing.tar.xz").as_uri())
    data = tmp_path / "data"
    (data / "source").mkdir(parents=True)
    (data / "source" / "keep.csv").write_text("keep")
    assert demo_reset.fetch_bundle(data) != ""
    assert (data / "source" / "keep.csv").exists()


def test_incomplete_bundle_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("RI_DEMO_BUNDLE_URL", _bundle(tmp_path, with_db=False))
    data = tmp_path / "data"
    assert demo_reset.fetch_bundle(data) == "the download was incomplete"
    assert not (data / "source").exists()
    assert demo_reset.fetch_bundle(data, with_db=False) == ""   # files alone are fine for a reset


def test_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv("RI_DEMO_BUNDLE_URL", "")
    assert demo_reset.fetch_bundle(tmp_path) == "turned off"
