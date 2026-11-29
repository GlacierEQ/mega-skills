"""Behavioural tests for skills/wordpress-pro/scripts/wp_analyze.py.

Each test runs the documented CLI via subprocess and asserts on the parsed
JSON payload. Fixtures are written to a temp dir so the analyzer never
touches the repository.
"""
import json
from pathlib import Path
import subprocess
import sys

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "wp_analyze.py"

INSECURE_PHP = """<?php
function my_plugin_handle() {
    global $wpdb;
    $rows = $wpdb->get_results("SELECT * FROM wp_users WHERE id = " . $_POST['id']);
    $name = $_POST['name'];
    echo $name;
    wp_enqueue_script('app', '/app.js');
    wp_enqueue_style('app', '/app.css');
    $old = create_function('$a', 'return $a;');
    add_action('wpmu_options', 'cb');
    $label = __('Hello');
}
"""

SECURE_PHP = """<?php
function my_plugin_handle() {
    if (!wp_verify_nonce($_POST['nonce'], 'my_action')) {
        wp_die(esc_html__('bad nonce', 'my-plugin'));
    }
    global $wpdb;
    $rows = $wpdb->get_results(
        $wpdb->prepare(
            "SELECT * FROM {$wpdb->prefix}users WHERE id = %d",
            absint($_POST['id'])
        )
    );
    $name = sanitize_text_field(wp_unslash($_POST['name']));
    echo esc_html($name);
    wp_enqueue_script('app', '/app.js', array(), '1.0.0', true);
    wp_enqueue_style('app', '/app.css', array(), '2.3.4');
    $label = esc_html__('Hello', 'my-plugin');
}
"""


def write_tree(base: Path, files: dict) -> Path:
    for rel, body in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    return base


def run_cli(args) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


def run_json(path: Path) -> dict:
    result = run_cli([str(path), "--json"])
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_insecure_fixture_reports_expected_rules(tmp_path):
    root = write_tree(tmp_path / "insecure", {"plugin.php": INSECURE_PHP})
    data = run_json(root)
    rules = {f["rule"] for f in data["findings"]}

    assert "db_query_without_prepare" in rules
    assert "missing_nonce_check" in rules
    assert "unescaped_output" in rules
    assert "enqueue_without_version" in rules
    assert "deprecated_function" in rules
    assert "deprecated_hook" in rules
    assert "missing_text_domain" in rules

    summary = data["summary"]
    assert summary["enqueue_without_version"] == 2  # script + style
    assert data["files_scanned"] == 1
    assert data["status"] == "ok"


def test_secure_fixture_is_clean(tmp_path):
    root = write_tree(tmp_path / "secure", {"plugin.php": SECURE_PHP})
    data = run_json(root)
    assert data["findings"] == []
    assert data["files_scanned"] == 1


def test_escaping_on_every_line_does_not_false_positive(tmp_path):
    body = (
        "<?php\n"
        "function t() {\n"
        "    $u = esc_url($url);\n"
        "    echo '<a href=\"' . $u . '\">' . esc_html__($label, 'dom') . '</a>';\n"
        "    echo wp_kses_post($content);\n"
        "}\n"
    )
    root = write_tree(tmp_path / "safe", {"t.php": body})
    data = run_json(root)
    assert [f for f in data["findings"] if f["rule"] == "unescaped_output"] == []


def test_deprecated_php_and_hook_both_flagged(tmp_path):
    body = (
        "<?php\n"
        "create_function('$x', 'return $x;');\n"
        "add_filter('wpmu_update_options', 'cb');\n"
    )
    root = write_tree(tmp_path / "dep", {"d.php": body})
    data = run_json(root)
    rules = {f["rule"] for f in data["findings"]}
    assert "deprecated_function" in rules
    assert "deprecated_hook" in rules


def test_findings_are_line_annotated(tmp_path):
    root = write_tree(tmp_path / "lines", {"plugin.php": INSECURE_PHP})
    data = run_json(root)
    for finding in data["findings"]:
        assert finding["line"] >= 1
        assert finding["severity"] in {"high", "medium", "low"}
        assert finding["message"]


def test_comments_are_ignored(tmp_path):
    body = (
        "<?php\n"
        "// echo $dangerous;\n"
        "/* wp_enqueue_script('x', '/x.js'); */\n"
        "function ok() { return 1; }\n"
    )
    root = write_tree(tmp_path / "comments", {"c.php": body})
    data = run_json(root)
    assert data["findings"] == []


def test_empty_directory_reports_no_php_files(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    data = run_json(root)
    assert data["files_scanned"] == 0
    assert data["status"] == "no_php_files"
    assert data["findings"] == []


def test_negative_case_missing_path_is_nonzero(tmp_path):
    result = run_cli([str(tmp_path / "does-not-exist"), "--json"])
    assert result.returncode != 0
    assert "does not exist" in result.stderr


def test_negative_case_file_not_directory_is_nonzero(tmp_path):
    file_path = tmp_path / "single.php"
    file_path.write_text("<?php echo 1;", encoding="utf-8")
    result = run_cli([str(file_path), "--json"])
    assert result.returncode != 0
    assert "not a directory" in result.stderr


def test_help_exits_zero():
    result = run_cli(["--help"])
    assert result.returncode == 0
    assert "usage" in result.stdout.lower()