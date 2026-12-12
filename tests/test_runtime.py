import shlex

from foamdesk.server.runtime import environment, foam_environment_scope, run_foam


def test_openfoam_environment_is_reused_only_within_a_request(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bindir = tmp_path / "foam bin"
    bindir.mkdir()
    foam_run = bindir / "foamRun"
    foam_dict = bindir / "foamDictionary"
    foam_run.touch(mode=0o700)
    foam_dict.write_text('#!/bin/sh\nprintf "%s\\n%s\\n" "$WM_PROJECT_VERSION" "$1"\n')
    foam_dict.chmod(0o700)
    bashrc = tmp_path / "bashrc"

    def configure(version):
        bashrc.write_text(
            'printf "source\\n" >> setup-count\n'
            f'export PATH={shlex.quote(str(bindir))}:"$PATH"\n'
            f"export WM_PROJECT_VERSION={version}\n"
        )

    value = 'a list with spaces (1 2 3) and "$variables"'
    configure(14)
    with foam_environment_scope():
        assert environment(str(bashrc))["foamRun"] == str(foam_run)
        for _ in range(2):
            assert run_foam(str(bashrc), ["foamDictionary", value]).splitlines() == ["14", value]
    assert (tmp_path / "setup-count").read_text().splitlines() == ["source"]

    configure(15)
    with foam_environment_scope():
        assert environment(str(bashrc))["version"] == "15"
        assert run_foam(str(bashrc), ["foamDictionary", value]).splitlines() == ["15", value]
    assert (tmp_path / "setup-count").read_text().splitlines() == ["source", "source"]
