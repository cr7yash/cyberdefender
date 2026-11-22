# Author: Praharsha Nelaturi (94725656)
# File: ui/app.py — Streamlit UI: enter a description and requirements, run the agents, inspect the results
"""AI Coder UI. Run with ``streamlit run ui/app.py`` from the repo root."""
from __future__ import annotations

import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # `streamlit run` puts only ui/ on the path

import streamlit as st  # noqa: E402

from ui import helpers  # noqa: E402


def init_state() -> None:
    """Create the session keys the page uses, once per browser session."""
    st.session_state.setdefault("description", "")
    st.session_state.setdefault("requirements", "")
    st.session_state.setdefault("result", None)
    st.session_state.setdefault("job", None)
    st.session_state.setdefault("run_error", "")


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
        show_events(job)
        if job.error:
            st.error(job.error)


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


main()
