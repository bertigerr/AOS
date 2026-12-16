.PHONY: test

# Daily pre-MVP run. CI and pre-commit still run the entire suite.
test:
	.venv/bin/pytest -rs tests/test_clean_room.py tests/test_init_and_db.py \
		tests/test_cli_and_telegram.py tests/test_mmu.py tests/test_turn_safety.py \
		tests/test_runtime_and_syscalls.py tests/test_secret_broker_and_ctl.py \
		tests/test_budget.py::test_strict_root_dispatch_no_write_lock_and_uncertain_debit \
		tests/test_release.py::test_only_owner_recovers_and_never_replays_dispatched_tools \
		tests/test_release.py::test_linux_worker_namespaces_and_readonly_verifier \
		tests/test_release.py::test_starter_text_worker_uses_only_brief_and_injected_transport
