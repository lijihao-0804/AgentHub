"""Document-only checks do not import production or fetch remote resources."""

import pytest

from scripts import convergence_docs as docs


def test_local_targets_resolve_relative_to_source_not_process(tmp_path):
    path = tmp_path / "notes.md"
    (tmp_path / "有 空格.md").write_text("本文", encoding="utf-8")
    path.write_text(
        "[ok](有%20空格.md#section) [remote](https://invalid.example/a)\n"
        "```markdown\n[example](absent.md)\n```\n",
        encoding="utf-8",
    )
    assert docs.check(tmp_path, [path.name]) == []
    (tmp_path / "有 空格.md").unlink()
    assert len(docs.check(tmp_path, [path.name])) == 1


@pytest.mark.parametrize(
    "filename, bad",
    [
        ("a.json", '{"a":2,"a":3}'),
        ("a.json", '{"cost": NaN}'),
        ("a.csv", "a,b\n1"),
        ("a.csv", "a,a\n1,2"),
        ("a.rst", ".. image:: missing.png"),
        ("a.rst", "`missing <gone.md>`_"),
        ("a.md", "[bad](../secrets)"),
        ("a.md", "<<<<<<< HEAD\nfoo"),
        ("a.md", "~~~python\npass"),
        ("a.md", "[local](file:///C:/data)"),
        ("a.md", "[example]: missing.md"),
    ],
)
def test_reject_broken_documents(tmp_path, filename, bad):
    (tmp_path / filename).write_text(bad, encoding="utf-8")
    assert docs.check(tmp_path, [filename])


def test_deleted_document_checks_reverse_references(tmp_path, monkeypatch):
    path = tmp_path / "current.md"
    path.write_text("[old](gone.md)", encoding="utf-8")
    monkeypatch.setattr(docs, "_tracked_docs", lambda root: [path])
    assert docs.check(tmp_path, ["gone.md"])
    path.write_text("revised", encoding="utf-8")
    assert docs.check(tmp_path, ["gone.md"]) == []
    # The deleted path must be checked even after an unrelated old absolute link.
    path.write_text("[old](E:/draft) [other](<https://[bad>) [removed](abc.png)", encoding="utf-8")
    assert docs.check(tmp_path, ["gone.md"]) == []
    assert "references removed file" in docs.check(tmp_path, ["abc.png"])[0]


@pytest.mark.parametrize("suffix", ["png", "jpg", "webp"])
def test_selected_image_checks_content(tmp_path, suffix):
    from PIL import Image

    image = tmp_path / f"chart.{suffix}"
    Image.new("RGB", (10, 12)).save(image)
    assert docs.check(tmp_path, [image.name]) == []
    image.write_bytes(b"invalid")
    assert docs.check(tmp_path, [image.name])


def test_document_only_evidence_formats(tmp_path):
    xml = tmp_path / "ci-junit.xml"
    xml.write_text("<testsuites><testsuite/></testsuites>")
    (tmp_path / "report.txt").write_text("check results")
    (tmp_path / "build.log").write_text("completed")
    assert docs.check(tmp_path, [xml.name, "report.txt", "build.log"]) == []
    for bad in ("<testsuites>", "<!DOCTYPE report><testsuites/>", "<other/>"):
        xml.write_text(bad)
        assert docs.check(tmp_path, [xml.name])


def test_no_duplicate_project_examples(tmp_path):
    path = tmp_path / docs.REVIEW / "project-check.json"
    path.parent.mkdir(parents=True)
    data = '{"id":"a","question":"q","must":"m","forbid":"f","material":"s"}'
    path.write_text("[" + data + "," + data + "]", encoding="utf-8")
    assert docs.check(tmp_path, [str(path)])
