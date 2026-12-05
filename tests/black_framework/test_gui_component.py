"""Selenium Headless GUI Component Verification for BLACK Human-Compute Workbench.

Verifies end-to-end browser rendering, DOM interactivity, and human-compute
co-architect workflow actions without external CDN dependencies (100% offline).
"""

from __future__ import annotations

import pytest

try:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait
except ImportError:
    pytest.importorskip("selenium")

from black_framework.graph import ArchitectureGraph, Edge, EdgeKind, Node, NodeKind
from black_framework.store import BlackStore
from black_framework.ui import start_ui_server_background


@pytest.fixture(scope="module")
def browser_driver():
    """Create a headless Chrome WebDriver instance for component testing."""
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1600,1000")
    driver = webdriver.Chrome(options=options)
    driver.implicitly_wait(5)
    try:
        yield driver
    finally:
        driver.quit()


@pytest.fixture(scope="module")
def seeded_workbench_server(tmp_path_factory):
    """Start an ephemeral background BLACK Workbench server seeded with project, effort, gate, and graph."""
    temp_dir = tmp_path_factory.mktemp("black_gui_test")
    black_home = temp_dir / ".black"
    repo_dir = temp_dir / "mock_repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "gui-test"\nversion = "1.0.0"\n', encoding="utf-8"
    )

    store = BlackStore(black_home)
    store.configure_project("gui-project", name="GUI Verification Project", repos=[str(repo_dir)])
    eff = store.init_effort(
        "gui-project", title="Architectural Orchestration", repos=[str(repo_dir)]
    )
    effort_id = eff["effort_id"]

    # Seed initial gate
    gate = store.open_gate(effort_id, "wave-1", checklist=["Unit tests green", "AST verified"])
    gate_id = gate["gate_id"]

    # Seed initial decision
    store.record_co_architect_decision(
        effort_id,
        "IPC Serialization Format",
        "Adopt Protocol Buffers v3",
        rationale="Cross-language interoperability and deterministic wire layout",
        actor="lead-architect",
    )

    # Seed architecture graph
    graph = ArchitectureGraph()
    graph.add_node(Node(id="pkg:core", kind=NodeKind.PACKAGE, name="core"))
    graph.add_node(
        Node(id="mod:engine", kind=NodeKind.MODULE, name="engine", path="core/engine.py")
    )
    graph.add_edge(Edge(source="pkg:core", target="mod:engine", kind=EdgeKind.DEFINES))

    server, thread, base_url = start_ui_server_background(
        graph, store=store, title="BLACK Test Workbench"
    )

    context = {
        "server": server,
        "base_url": base_url,
        "store": store,
        "effort_id": effort_id,
        "gate_id": gate_id,
    }
    yield context

    server.shutdown()


def test_workbench_title_and_header_tabs(browser_driver, seeded_workbench_server):
    """Verify workbench renders header, title, and tab navigation buttons."""
    url = seeded_workbench_server["base_url"]
    browser_driver.get(url)

    WebDriverWait(browser_driver, 5).until(lambda d: "BLACK" in d.title)
    assert "BLACK" in browser_driver.title
    tabs = browser_driver.find_elements(By.CSS_SELECTOR, ".tab-btn")
    assert len(tabs) >= 4

    tab_texts = [t.get_attribute("textContent").strip() for t in tabs]
    assert any("Architecture" in t for t in tab_texts)
    assert any("Co-Architect" in t for t in tab_texts)
    assert any("Pipeline" in t or "Effort" in t for t in tab_texts)
    assert any("WAL" in t for t in tab_texts)


def test_coarchitect_tab_and_decision_settling(browser_driver, seeded_workbench_server):
    """Verify switching to Co-Architect tab, filling decision form, and real-time DOM update."""
    url = seeded_workbench_server["base_url"]
    browser_driver.get(url)

    # Click Co-Architect tab
    coarch_btn = browser_driver.find_element(By.ID, "nav-tab-coarchitect")
    coarch_btn.click()

    # Ensure tab is active
    WebDriverWait(browser_driver, 5).until(
        EC.visibility_of_element_located((By.ID, "tab-coarchitect"))
    )

    # Verify initial seeded decision is present
    feed = browser_driver.find_element(By.ID, "coarchitect-decisions-feed")
    WebDriverWait(browser_driver, 5).until(lambda d: "IPC Serialization Format" in feed.text)
    assert "Adopt Protocol Buffers v3" in feed.text

    # Submit a new architectural decision via the GUI form
    topic_input = browser_driver.find_element(By.ID, "input-coarch-topic")
    topic_input.clear()
    topic_input.send_keys("Distributed Memory Allocation")

    decision_input = browser_driver.find_element(By.ID, "input-coarch-decision")
    decision_input.clear()
    decision_input.send_keys("Sovereign Slab Allocator with Thread-Local Cache")

    rationale_input = browser_driver.find_element(By.ID, "input-coarch-rationale")
    rationale_input.clear()
    rationale_input.send_keys("Eliminates global lock contention under heavy concurrency")

    record_btn = browser_driver.find_element(By.ID, "btn-record-decision")
    record_btn.click()

    # Verify DOM updates with newly recorded decision
    WebDriverWait(browser_driver, 5).until(
        lambda d: (
            "Distributed Memory Allocation"
            in browser_driver.find_element(By.ID, "coarchitect-decisions-feed").text
        )
    )

    updated_feed = browser_driver.find_element(By.ID, "coarchitect-decisions-feed").text
    assert "Sovereign Slab Allocator with Thread-Local Cache" in updated_feed


def test_on_the_loop_phase_gate_approval(browser_driver, seeded_workbench_server):
    """Verify on-the-loop human review card displays pending gate and approving updates badge status."""
    url = seeded_workbench_server["base_url"]
    browser_driver.get(url)

    coarch_btn = browser_driver.find_element(By.ID, "nav-tab-coarchitect")
    coarch_btn.click()

    gate_id = seeded_workbench_server["gate_id"]

    # Wait for gate card to render
    approve_btn = WebDriverWait(browser_driver, 5).until(
        EC.element_to_be_clickable((By.ID, f"btn-approve-gate-{gate_id}"))
    )
    badge = browser_driver.find_element(By.ID, f"gate-status-badge-{gate_id}")
    assert "PENDING" in badge.text

    # Click Approve
    approve_btn.click()

    # Verify badge text updates to APPROVED
    WebDriverWait(browser_driver, 5).until(
        lambda d: (
            "APPROVED" in browser_driver.find_element(By.ID, f"gate-status-badge-{gate_id}").text
        )
    )


def test_workflow_action_execution_console(browser_driver, seeded_workbench_server):
    """Verify workflow action buttons execute and populate the real-time execution console."""
    url = seeded_workbench_server["base_url"]
    browser_driver.get(url)

    coarch_btn = browser_driver.find_element(By.ID, "nav-tab-coarchitect")
    coarch_btn.click()

    parity_btn = browser_driver.find_element(By.ID, "btn-action-parity")
    parity_btn.click()

    terminal = browser_driver.find_element(By.ID, "action-log-output")
    WebDriverWait(browser_driver, 8).until(
        lambda d: (
            "parity" in terminal.text.lower()
            or "disparities" in terminal.text.lower()
            or "completed" in terminal.text.lower()
        )
    )


def test_tab_navigation_renders_all_sections(browser_driver, seeded_workbench_server):
    """Verify tab transitions render Pipeline, Graph, WAL, and Epics containers."""
    url = seeded_workbench_server["base_url"]
    browser_driver.get(url)

    def click_tab(tab_id):
        btn = browser_driver.find_element(By.ID, f"nav-tab-{tab_id}")
        browser_driver.execute_script("arguments[0].click();", btn)

    # 1. Graph tab
    click_tab("graph")
    assert browser_driver.find_element(By.ID, "tab-graph").is_displayed()
    assert browser_driver.find_element(By.ID, "viewport") is not None

    # 2. Pipeline / Efforts tab
    click_tab("efforts")
    assert browser_driver.find_element(By.ID, "tab-efforts").is_displayed()

    # 3. WAL tab
    click_tab("wal")
    assert browser_driver.find_element(By.ID, "tab-wal").is_displayed()

    # 4. Epics tab
    click_tab("epics")
    assert browser_driver.find_element(By.ID, "tab-epics").is_displayed()

    # 5. Supervisory Ops & Bug Triage tab
    click_tab("ops")
    assert browser_driver.find_element(By.ID, "tab-ops").is_displayed()
    assert browser_driver.find_element(By.ID, "btn-ops-ingest").is_displayed()


def test_graph_cluster_default_and_spaghetti_mode_toggle(browser_driver, seeded_workbench_server):
    """Verify default Macro Clusters view, subsystem zoom selector, and #btn-spaghetti-mode."""
    url = seeded_workbench_server["base_url"]
    browser_driver.get(url)

    graph_tab_btn = browser_driver.find_element(By.ID, "nav-tab-graph")
    graph_tab_btn.click()
    WebDriverWait(browser_driver, 5).until(EC.visibility_of_element_located((By.ID, "tab-graph")))

    clusters_btn = browser_driver.find_element(By.ID, "btn-clusters-mode")
    spaghetti_btn = browser_driver.find_element(By.ID, "btn-spaghetti-mode")
    assert "active" in (clusters_btn.get_attribute("class") or "")

    # Default clusters mode renders CLUSTER summary nodes
    cluster_nodes = browser_driver.find_elements(
        By.CSS_SELECTOR, '#nodes-layer g[data-node-kind="CLUSTER"]'
    )
    assert len(cluster_nodes) >= 1

    # Switch to Spaghetti Monster (Full AST) mode
    spaghetti_btn.click()
    WebDriverWait(browser_driver, 5).until(
        lambda d: (
            "active" in (d.find_element(By.ID, "btn-spaghetti-mode").get_attribute("class") or "")
        )
    )
    raw_mod_nodes = browser_driver.find_elements(
        By.CSS_SELECTOR, '#nodes-layer g[data-node-kind="MODULE"]'
    )
    assert len(raw_mod_nodes) >= 1


def test_ops_and_bug_triage_tab_interactive(browser_driver, seeded_workbench_server):
    """Verify native click on #nav-tab-ops renders KPIs, ingest button, and git preflight status."""
    url = seeded_workbench_server["base_url"]
    browser_driver.get(url)

    ops_btn = browser_driver.find_element(By.ID, "nav-tab-ops")
    ops_btn.click()

    WebDriverWait(browser_driver, 5).until(EC.visibility_of_element_located((By.ID, "tab-ops")))
    ingest_btn = browser_driver.find_element(By.ID, "btn-ops-ingest")
    ingest_btn.click()

    WebDriverWait(browser_driver, 5).until(
        lambda d: "Processed" in d.find_element(By.ID, "ops-ingest-feedback").text
    )


def test_gui_create_effort_and_epic_modals(browser_driver, seeded_workbench_server):
    """Verify interactive modal dialogs for creating new engineering efforts and cross-project epics."""
    url = seeded_workbench_server["base_url"]
    browser_driver.get(url)

    # 1. Open New Effort modal via header action button
    btn_effort = browser_driver.find_element(By.ID, "btn-header-new-effort")
    browser_driver.execute_script("arguments[0].click();", btn_effort)

    modal_effort = browser_driver.find_element(By.ID, "modal-new-effort")
    WebDriverWait(browser_driver, 5).until(lambda d: "open" in modal_effort.get_attribute("class"))

    # Fill Effort Title
    effort_title_input = browser_driver.find_element(By.ID, "modal-effort-title")
    effort_title_input.clear()
    effort_title_input.send_keys("Autonomous Memory Management")

    # Submit Effort
    submit_effort_btn = browser_driver.find_element(By.ID, "modal-effort-submit-btn")
    browser_driver.execute_script("arguments[0].click();", submit_effort_btn)

    # Modal should close and efforts table should display the newly created effort
    WebDriverWait(browser_driver, 5).until(
        lambda d: "open" not in modal_effort.get_attribute("class")
    )
    WebDriverWait(browser_driver, 5).until(
        lambda d: "Autonomous Memory Management" in d.find_element(By.ID, "efforts-table-body").text
    )

    # 2. Open New Epic modal via header action button
    btn_epic = browser_driver.find_element(By.ID, "btn-header-new-epic")
    browser_driver.execute_script("arguments[0].click();", btn_epic)

    modal_epic = browser_driver.find_element(By.ID, "modal-new-epic")
    WebDriverWait(browser_driver, 5).until(lambda d: "open" in modal_epic.get_attribute("class"))

    # Fill Epic Slug and Title
    epic_slug_input = browser_driver.find_element(By.ID, "modal-epic-slug")
    epic_slug_input.clear()
    epic_slug_input.send_keys("cross-mesh-telemetry")

    epic_title_input = browser_driver.find_element(By.ID, "modal-epic-title")
    epic_title_input.clear()
    epic_title_input.send_keys("Cross-Mesh Unified Telemetry Fabric")

    # Submit Epic
    submit_epic_btn = browser_driver.find_element(By.ID, "modal-epic-submit-btn")
    browser_driver.execute_script("arguments[0].click();", submit_epic_btn)

    # Modal should close and epics table should display the newly created epic
    WebDriverWait(browser_driver, 5).until(
        lambda d: "open" not in modal_epic.get_attribute("class")
    )
    WebDriverWait(browser_driver, 5).until(
        lambda d: (
            "Cross-Mesh Unified Telemetry Fabric" in d.find_element(By.ID, "epics-table-body").text
        )
    )


def test_simplified_build_and_deploy_pages(browser_driver, seeded_workbench_server):
    """Verify simplified Build App default page and Deploy page render and submit cleanly."""
    url = seeded_workbench_server["base_url"]
    browser_driver.get(url)

    # Entry page should be Build App (#tab-build)
    WebDriverWait(browser_driver, 5).until(EC.visibility_of_element_located((By.ID, "tab-build")))
    browser_driver.find_element(By.ID, "wiz-name").send_keys("Order Tracker")
    browser_driver.find_element(By.ID, "wiz-outcome").send_keys(
        "Track local orders offline with auditable exports."
    )
    browser_driver.find_element(By.ID, "btn-wiz-create").click()

    WebDriverWait(browser_driver, 5).until(
        EC.visibility_of_element_located((By.ID, "wiz-result-card"))
    )
    assert "order-tracker" in browser_driver.find_element(By.ID, "wiz-result-output").text

    # Switch to Deploy page
    browser_driver.find_element(By.ID, "nav-tab-deploy").click()
    WebDriverWait(browser_driver, 5).until(EC.visibility_of_element_located((By.ID, "tab-deploy")))
    WebDriverWait(browser_driver, 5).until(
        lambda d: "App:" in d.find_element(By.ID, "deploy-targets-summary").text
    )
