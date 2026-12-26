import pytest

from musix.utils.paths import files_url_template, to_host_path

TEMPLATE = "{origin}/modules/icewhale_files/index.html#/files/{path}"


@pytest.fixture
def host_paths(monkeypatch):
    monkeypatch.setenv("MUSIX_HOST_PATHS", "/music=/HD_1_TB/Músicas")


class TestToHostPath:
    def test_replaces_the_prefix(self, host_paths):
        assert to_host_path("/music/2Pac/[1991] 2Pacalypse Now") == "/HD_1_TB/Músicas/2Pac/[1991] 2Pacalypse Now"

    def test_the_folder_of_the_pair_itself(self, host_paths):
        assert to_host_path("/music") == "/HD_1_TB/Músicas"
        assert to_host_path("/music/") == "/HD_1_TB/Músicas"

    def test_a_folder_that_only_starts_with_the_same_text_does_not_match(self, host_paths):
        assert to_host_path("/music2/song.mp3") is None
        assert to_host_path("/musical") is None

    def test_the_first_pair_that_holds_the_path_wins(self, monkeypatch):
        monkeypatch.setenv("MUSIX_HOST_PATHS", "/music/live=/HD_2/Live ; /music=/HD_1/Músicas;/other=/HD_3")

        assert to_host_path("/music/live/a") == "/HD_2/Live/a"
        assert to_host_path("/music/studio/a") == "/HD_1/Músicas/studio/a"
        assert to_host_path("/other/x") == "/HD_3/x"

    def test_without_configuration(self, monkeypatch):
        monkeypatch.delenv("MUSIX_HOST_PATHS", raising=False)

        assert to_host_path("/music/a") is None

    def test_broken_pairs_are_ignored(self, monkeypatch):
        monkeypatch.setenv("MUSIX_HOST_PATHS", "nothing;=/x;/y=;/music=/HD")

        assert to_host_path("/music/a") == "/HD/a"
        assert to_host_path("/y/a") is None

    def test_accents_and_spaces_are_kept(self, host_paths):
        assert to_host_path("/music/Música Brasileira/Ação e Reação") == "/HD_1_TB/Músicas/Música Brasileira/Ação e Reação"

    def test_the_template(self, monkeypatch):
        monkeypatch.delenv("MUSIX_FILES_URL", raising=False)
        assert files_url_template() is None

        monkeypatch.setenv("MUSIX_FILES_URL", f" {TEMPLATE} ")
        assert files_url_template() == TEMPLATE
