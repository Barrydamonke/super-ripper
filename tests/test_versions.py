import pytest

from disc_ripper import versions


def test_suggest_label():
    assert versions.suggest_label("dvd", 576) == "DVD 576p"
    assert versions.suggest_label("bluray", 1080) == "Blu-ray 1080p"
    assert versions.suggest_label("dvd", None) == "DVD"
    assert versions.suggest_label("bluray", 0) == "Blu-ray"


@pytest.mark.parametrize("label", ["", "   ", "x" * 61, "a/b", "a" + chr(92) + "b", "a:b", "a*b", "a?b", 'a"b', "a<b", "a>b",
                                   "a|b", "a\tb", "a\x00b", ".hidden", "trailing.", " lead", "trail ", "a\nb"])
def test_check_label_refuses(label):
    assert versions.check_label(label)


@pytest.mark.parametrize("label", ["DVD 576p", "Extended Cut", "x" * 60, "Director's Cut (4K)", "A.B"])
def test_check_label_accepts(label):
    assert versions.check_label(label) is None


def test_version_name_and_eligible():
    assert versions.version_name("Elf (2003)", "DVD 480p", ".mkv") == "Elf (2003) - DVD 480p.mkv"
    assert versions.is_eligible("Elf (2003)", "Elf (2003) - Bluray-1080p.mkv")
    assert not versions.is_eligible("Elf (2003)", "Elf (2003).mkv")
    assert not versions.is_eligible("Elf (2003)", "Elf (2003)- x.mkv")


def test_labels_in():
    names = ["Elf (2003) - DVD 480p.mkv", "Elf (2003) - Extended.mp4", "Elf (2003).mkv", "Elf (2003) - x.txt",
             "Other - y.mkv", "Elf (2003) - a.partial"]
    assert versions.labels_in("Elf (2003)", names) == ["DVD 480p", "Extended"]


def test_default_version_prefers_highest_resolution():
    assert versions.default_version(["DVD 480p", "Blu-ray 1080p"]) == "Blu-ray 1080p"
    assert versions.default_version(["Bluray-1080p", "WEB-720p", "Extended"]) == "Bluray-1080p"
    assert versions.default_version(["1080i", "720p"]) == "1080i"


def test_default_version_alphabetical_for_the_rest():
    assert versions.default_version(["theatrical", "Extended Cut"]) == "Extended Cut"
    # resolution names come before the others
    assert versions.default_version(["Extended", "DVD 480p"]) == "DVD 480p"
    assert versions.default_version(["solo"]) == "solo"
