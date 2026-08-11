# 0005: Standard-library tests and a non-destructive example plugin

The automated suite uses `unittest`, temporary directories, local subprocesses,
and fake agents. No test contacts a model API, so test execution is predictable
and needs no additional test framework dependency.

The repository ships one manifest-discovered completion plugin. It only prints
an event summary and demonstrates the contract without changing project data.
