"""Inventory of managed entry points and effect owners, enforced in CI."""
import ast
from collections import Counter
from pathlib import Path

import pytest

from airlock.capabilities import REGISTRY, invoke


SENSITIVE = set("""
    Popen run check_output check_call system popen spawnv execv create_subprocess_exec create_subprocess_shell
    _invoke run_child owned_process run_test_gate invoke run_adapter read_packet write_repair execute execute_unit
    put record commit restore write_text write_json write_bytes add_parser
    planned_review repair_repository review_repository finalize _receipt
""".split())


def effects(name, source):
    tree = ast.parse(source)
    aliases = {a.asname: a.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
               for a in node.names if a.asname}
    calls = Counter()

    def visit(node, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope += "." + node.name
        if isinstance(node, ast.Call):
            target = node.func
            symbol = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
            symbol = aliases.get(symbol, symbol)
            if symbol in SENSITIVE:
                if symbol == "add_parser":
                    symbol += "/" + ast.literal_eval(node.args[0])
                calls[scope, symbol] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, name)
    return calls


def inventory():
    source = Path(__file__).resolve().parents[1] / "src"
    observed = Counter()
    for file in source.rglob("*.py"):
        observed.update(effects(file.relative_to(source).with_suffix("").as_posix(), file.read_text()))
    return observed


# Each entry owns only the named effects. Counts also catch additional
# calls inside an existing owner. The CLI never owns provider or journal I/O.
OWNERS = {
    "_provider_group._active.current": "execute",
    "_provider_group.main": "Popen",
    "accounting.metrics": "execute",
    "adapters/base.AgentAdapter.run": "run",
    "cli.build_parser": "add_parser/cancel add_parser/capabilities add_parser/inspect add_parser/repair add_parser/review",
    "cli.main": "planned_review repair_repository review_repository",
    "evidence.run_adapter": "run",
    "execution._communicate": "put",
    "execution.execute": "commit put put put restore",
    "execution.run_child": "owned_process",
    "git_workspace.GitWorkspace._git": "run",
    "git_workspace.GitWorkspace._git_paths": "run",
    "inventory._blobs": "run",
    "inventory._git": "run",
    "journal.Journal._owner": "execute",
    "journal.Journal._read": "execute",
    "journal.Journal.launch": "execute",
    "journal.Journal.put": "execute execute execute",
    "journal._db": "execute execute execute",
    "journal.cancel": "execute",
    "journal.commit": "put",
    "journal.lease": "execute",
    "journal.restore": "commit",
    "owned_process.owned_process": "Popen",
    "planned.Round.repair": "execute_unit",
    "planned.Round.review": "execute_unit execute_unit finalize record",
    "planned.Round.units": "execute_unit record",
    "journal.receipt_status": "_receipt",
    "planned._drive": "record record record restore",
    "planned.execute_unit": "execute execute execute",
    "planned.execute_unit.gate": "run_test_gate",
    "planned.execute_unit.read": "read_packet",
    "planned.execute_unit.write": "write_repair",
    "planned.planned_review": "_receipt record record write_json write_json write_json write_text",
    "planned.record": "put",
    "planned_provider.LocalProvider.invoke": "run_child",
    "planned_provider._invoke": "invoke",
    "planned_provider.read_packet": "_invoke run write_text write_text",
    "planned_provider.write_repair": "_invoke",
    "repair._write_state": "write_json",
    "repair.repair_repository": "review_repository run_adapter " + "write_json " * 4 + "write_text write_text",
    "repair.repair_repository.transition": "write_json",
    "review.review_repository": "run_adapter run_test_gate " + "write_json " * 20 + "write_text " * 8,
    "run_store.RunStore.write_json": "write_text",
    "test_gate.run_test_gate": "Popen owned_process",
}


def test_entry_owners():
    expected = Counter(("airlock/" + owner, effect)
                       for owner, symbols in OWNERS.items() for effect in symbols.split())
    observed = inventory()
    assert observed == expected, (observed - expected, expected - observed)
    assert set(REGISTRY) == {"review." + suffix for suffix in """
        scope.freeze batch.plan impact.resolve failure.classify outcome.verify test.verify
        checkpoint.inspect checkpoint.commit checkpoint.restore unit.execute coverage.verify finalize
    """.split()}
    with pytest.raises(ValueError, match="controller-bound"):
        invoke("review.unit.execute", object(), "writer")
    with pytest.raises(TypeError):
        invoke("review.unit.execute", object(), "writer", guard=lambda: None)


def test_unregistered_effects():
    sample = """
from subprocess import Popen as launch
def extra():
    cli.add_parser('extra')
    launch(['synthetic'])
    provider.invoke()
    adapter.run()
    run.put('end', result)
    store.write_json('review.json', {})
"""
    assert effects("new", sample) == Counter(("new.extra", effect) for effect in
                                              ("add_parser/extra", "Popen", "invoke", "run", "put", "write_json"))
