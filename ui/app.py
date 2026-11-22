# Author: Praharsha Nelaturi (94725656)
# File: ui/app.py — Streamlit UI: enter a description and requirements, run the agents, inspect the results
"""AI Coder UI. Run with ``streamlit run ui/app.py`` from the repo root."""
from __future__ import annotations

import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # `streamlit run` puts only ui/ on the path

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from common.schemas import AppRun, RunResult  # noqa: E402
from ui import helpers  # noqa: E402


def init_state() -> None:
    """Create the session keys the page uses, once per browser session."""
    st.session_state.setdefault("description", "")
    st.session_state.setdefault("requirements", "")
    st.session_state.setdefault("result", None)
    st.session_state.setdefault("job", None)
    st.session_state.setdefault("run_error", "")
    st.session_state.setdefault("reruns", {})  # run id -> TestReport from "Re-run tests"
    st.session_state.setdefault("app_runs", {})  # run id -> (command, AppRun) from "Run app"


def load_example() -> None:
    """Fill both text areas with the CyberDefender example (button callback)."""
    st.session_state.description, st.session_state.requirements = helpers.load_example()


def sidebar() -> None:
    """Show the run options and the list of past runs."""
    with st.sidebar:
        st.header("Run options")
        choices = helpers.fr_ids(st.session_state.requirements)
        st.multiselect("Demo mode: only these FRs", choices, key="fr_subset",
                       help="Empty builds every FR. Two FRs finish in a few minutes.")
        st.toggle("Use cache", value=True, key="use_cache",
                  help="Off for the live usage demo: every LLM call then really runs and counts.")
        st.text_input("App command after the tests", key="app_command",
                      placeholder=helpers.default_app_command(st.session_state.get("fr_subset", [])),
                      help="Leave empty for the suggested command.")
        st.divider()
        st.header("Past runs")
        runs = helpers.list_runs()
        if runs:
            chosen = st.selectbox("Open a finished run", runs, index=None, placeholder="Choose a run")
            if chosen and st.button("Open run"):
                st.session_state.result = helpers.load_run(chosen)
        else:
            st.caption("No finished runs yet.")


def inputs() -> None:
    """Show the two input areas and the example button."""
    st.button("Load CyberDefender example", on_click=load_example)
    left, right = st.columns(2)
    left.text_area("Software description", key="description", height=320)
    right.text_area("Requirements", key="requirements", height=320,
                    help="Markdown with '## FR<n>' sections enables demo mode.")


def app_args() -> list[str] | None:
    """Work out the CLI arguments for the app run after the tests.

    Returns:
        The typed command split like a shell would, else the suggested command for the FR subset.
    """
    command = st.session_state.app_command.strip() or helpers.default_app_command(st.session_state.fr_subset)
    return shlex.split(command) if command else None


def start_run() -> None:
    """Start the pipeline in the background (Generate button callback)."""
    st.session_state.run_error = ""
    if not st.session_state.description.strip() or not st.session_state.requirements.strip():
        st.session_state.run_error = "Enter a software description and requirements first."
        return
    st.session_state.result = None
    st.session_state.job = helpers.PipelineJob(
        st.session_state.description, st.session_state.requirements, st.session_state.fr_subset,
        st.session_state.use_cache, app_args()).start()


def show_events(job: helpers.PipelineJob) -> None:
    """Show the job's progress messages in a status box.

    Args:
        job: the running or finished job.
    """
    events = job.snapshot()
    if job.running:
        label, state = f"Running… {events[-1][1] if events else 'start'}", "running"
    elif job.error or (job.result and job.result.errors):
        label, state = "Finished with errors", "error"
    else:
        label, state = "Finished", "complete"
    with st.status(label, state=state, expanded=job.running):
        for seconds, stage, message in events:
            st.markdown(f"`{seconds:7.1f}s` **{stage}** {message}")


@st.fragment(run_every=1.0)
def live_progress() -> None:
    """Redraw the progress every second while the job runs, then reload the page with its result."""
    job = st.session_state.job
    show_events(job)
    if not job.running:
        st.session_state.result = job.result
        st.rerun(scope="app")


def run_section() -> None:
    """Show the Generate button and the progress of the current run."""
    job = st.session_state.job
    st.button("Generate", type="primary", on_click=start_run, disabled=bool(job and job.running))
    if st.session_state.run_error:
        st.error(st.session_state.run_error)
    if job is None:
        return
    if job.running:
        live_progress()
    else:
        if st.session_state.result is None and job.result is not None:
            st.session_state.result = job.result  # finished between two redraws of the progress box
        show_events(job)
        if job.error:
            st.error(job.error)


def file_viewer(result: RunResult, paths: list[str], key: str) -> None:
    """Show a file list and the chosen file with syntax highlighting.

    Args:
        result: the run.
        paths: files to offer.
        key: widget key (unique per tab).
    """
    if not paths:
        st.info("No files.")
        return
    tree, view = st.columns([1, 3])
    chosen = tree.radio("Files", paths, key=key)
    view.code(helpers.read_run_file(result.run_id, chosen), language="python", line_numbers=True)


def code_tab(result: RunResult) -> None:
    """Show the generated source files and the architect's plan.

    Args:
        result: the run.
    """
    sources, _ = helpers.split_files(result)
    if result.plan is not None:
        st.caption(f"{len(result.plan.modules)} modules planned; entry point `{result.plan.entry_point}`")
    file_viewer(result, sources, "code_file")


def tests_tab(result: RunResult) -> None:
    """Show the generated test files and which test covers which acceptance criterion.

    Args:
        result: the run.
    """
    rows = helpers.ac_coverage_rows(result, st.session_state.reruns.get(result.run_id))
    if rows:
        missing = sum(r["status"] == "missing" for r in rows)
        st.markdown(f"**Acceptance criteria coverage** ({missing} criteria without a test)")
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    file_viewer(result, helpers.split_files(result)[1], "test_file")


def rerun_tests(run_id: str) -> None:
    """Re-run a run's tests and keep the report (Re-run tests button callback).

    A callback runs before the page is drawn, so the counts and the coverage table on this redraw
    already show the new report.

    Args:
        run_id: the run whose tests to re-run.
    """
    st.session_state.reruns[run_id] = helpers.rerun_tests(run_id)


def results_tab(result: RunResult) -> None:
    """Show test counts, the pass rate per repair round, failures, and a Re-run tests button.

    After "Re-run tests", the counts and failures show the re-run's report (the rounds stay as the
    pipeline recorded them).

    Args:
        result: the run.
    """
    rerun = st.session_state.reruns.get(result.run_id)
    report = rerun or result.test_report
    if rerun is not None:
        st.info(f"Showing the re-run: {rerun.passed} passed, {rerun.failed} failed, {rerun.errors} errors")
    a, b, c = st.columns(3)
    a.metric("Passed", report.passed)
    b.metric("Failed", report.failed)
    c.metric("Errors", report.errors)
    rounds = helpers.round_rows(result)
    if rounds:
        st.markdown("**Pass rate per repair round**")
        frame = pd.DataFrame(rounds)
        st.dataframe(frame, hide_index=True, width="stretch")
        st.bar_chart(frame, x="round", y="pass rate %", sort=False)  # keep round order
    for failure in report.failures:
        with st.expander(f"❌ {failure.test}"):
            st.code(failure.message)
    st.button("Re-run tests", help="Runs pytest again through the test_runner MCP server",
              on_click=rerun_tests, args=(result.run_id,))


def show_app_run(run: AppRun, command: str) -> None:
    """Show one run of the generated app.

    Args:
        run: exit code and output.
        command: the arguments it was run with.
    """
    (st.success if run.exit_code == 0 else st.error)(f"`{command}` exited with code {run.exit_code}")
    st.code(run.stdout or "(no output)", language="text")
    if run.stderr:
        st.code(run.stderr, language="text")


def run_app_tab(result: RunResult) -> None:
    """Run the generated CLI with a command the user types, through the test_runner MCP server.

    Args:
        result: the run.
    """
    if result.plan is None:
        st.info("No plan, so there is no app to run.")
        return
    st.caption(f"Runs `python -m {result.plan.entry_point.removesuffix('.py').replace('/', '.')} <command>` "
               "in the run folder (sample files are in inputs/samples/).")
    if result.app_run is not None:
        st.markdown("**Run during the pipeline**")
        show_app_run(result.app_run, " ".join(result.app_args))
    default = " ".join(result.app_args) or helpers.default_app_command(result.fr_subset)
    command = st.text_input("Command", value=default, key=f"app_cmd_{result.run_id}")
    if st.button("Run app"):
        with st.spinner("Running the app…"):
            st.session_state.app_runs[result.run_id] = (command, helpers.run_app(
                result.run_id, result.plan.entry_point, shlex.split(command)))
    if result.run_id in st.session_state.app_runs:
        st.markdown("**Your run**")
        command, run = st.session_state.app_runs[result.run_id]
        show_app_run(run, command)


def usage_tab(result: RunResult) -> None:
    """Show LLM calls and tokens per agent, totals, a chart, and MCP calls per server.

    Args:
        result: the run.
    """
    totals = result.totals
    a, b, c, d = st.columns(4)
    a.metric("LLM calls", totals.calls)
    b.metric("Prompt tokens", f"{totals.prompt_tokens:,}")
    c.metric("Completion tokens", f"{totals.completion_tokens:,}")
    d.metric("Cache hits", totals.cache_hits)
    frame = pd.DataFrame(helpers.usage_rows(result))
    st.dataframe(frame, hide_index=True, width="stretch")
    per_agent = frame[frame["agent"] != "TOTAL"]
    if not per_agent.empty:
        st.markdown("**Tokens per agent**")
        st.bar_chart(per_agent, x="agent", y=["prompt tokens", "completion tokens"], stack=True, sort=False)
    st.caption("Every HTTP call to Ollama counts, including JSON retries and each debugger tool-loop step. "
               "A cache hit costs 0 calls and 0 tokens. Ollama can omit prompt_eval_count for a cached "
               "prompt, which is then counted as 0.")
    servers = helpers.server_rows(result)
    if servers:
        st.markdown("**MCP tool calls per server**")
        st.bar_chart(pd.DataFrame(servers), x="server", y="MCP calls", horizontal=True)


def trace_tab(result: RunResult) -> None:
    """Show every MCP call of the run in order, with a filter by caller.

    Args:
        result: the run.
    """
    rows = helpers.trace_rows(result)
    if not rows:
        st.info("No MCP calls recorded.")
        return
    st.caption("The orchestrator calls the agents; the coder, tester and debugger call the workspace and "
               "test_runner servers themselves. Each agent sends its own calls back with its result.")
    st.dataframe(pd.DataFrame(helpers.call_graph_rows(result)), hide_index=True)
    callers = sorted({r["caller"] for r in rows})
    shown = st.multiselect("Callers", callers, default=callers, key=f"trace_callers_{result.run_id}")
    frame = pd.DataFrame([r for r in rows if r["caller"] in shown])
    st.dataframe(frame, hide_index=True, width="stretch")


def download_tab(result: RunResult) -> None:
    """Offer the generated project as a zip, plus the run's usage, trace and result reports.

    Args:
        result: the run.
    """
    downloads = helpers.run_downloads(result)
    if not downloads:
        st.info("Nothing to download for this run.")
    for label, name, data in downloads:
        mime = "application/zip" if name.endswith(".zip") else "application/json"
        st.download_button(f"Download {label}", data, file_name=name, mime=mime, key=f"dl_{name}")


def results_section() -> None:
    """Show the tabs for the current run's results."""
    result: RunResult | None = st.session_state.result
    if result is None:
        return
    st.subheader(f"Run {result.run_id}")
    if result.fr_subset:
        st.caption("Demo mode: " + ", ".join(result.fr_subset))
    for error in result.errors:
        st.warning(error)
    code, tests, test_results, app, usage, trace, download = st.tabs(
        ["Code", "Tests", "Test Results", "Run App", "LLM Usage", "Agent Trace", "Download"])
    with code:
        code_tab(result)
    with tests:
        tests_tab(result)
    with test_results:
        results_tab(result)
    with app:
        run_app_tab(result)
    with usage:
        usage_tab(result)
    with trace:
        trace_tab(result)
    with download:
        download_tab(result)


def main() -> None:
    """Draw the page."""
    st.set_page_config(page_title="AI Coder", layout="wide")
    init_state()
    st.title("AI Coder")
    st.caption("MCP multi-agent system: requirements → architect → coder + tester → debugger, "
               "all over MCP, with LLM usage tracked per agent.")
    sidebar()
    inputs()
    run_section()
    results_section()


main()
