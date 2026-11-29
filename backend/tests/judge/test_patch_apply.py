"""Fix Proof patch apply: structured LLM edits -> exact file bytes + a diff that `git apply --check` accepts."""
import re
import shutil
import subprocess

import pytest

from repojudge.core.parse import parse_file
from repojudge.judge.fix_proof_types import EditError, FileChange
from repojudge.judge.patch_apply import apply_edits, build_unified_diff, insert_maven_dependency

P = "src/main/java/de/app/web/ThingResource.java"
SRC = """package de.app.web;

import static de.app.Constants.A;

import java.util.List;
import java.util.Objects;

import org.springframework.web.bind.annotation.GetMapping;

import de.app.service.ThingService;

/**
 * REST controller for things.
 * Second line.
 */
@RestController
public class ThingResource {

    private static final String NAME = "thing"; // a {brace} in a comment

    @Value("${app.name}")
    private String appName;

    private final ThingService thingService;

    public ThingResource(ThingService thingService) {
        this.thingService = thingService;
    }

    /**
     * Gets a thing.
     *
     * @param id the id
     */
    @GetMapping("things/{id}")
    @EnforceAtLeastStudent
    public String getThing(long id) {
        if (id < 0) {
            return "none";
        }
        return thingService.find(id);
    }

    private int helper(int x) {
        return x + 1;
    }

    // count things
    @Override public int count() {
        return 0;
    }
}
"""
BLOBS = {P: SRC.encode()}
SIGNATURES = {"ThingResource": 26, "getThing": 37, "helper": 44, "count": 49}


def lines_of(data: bytes) -> list[str]:
    return data.decode().split("\n")


def test_signature_lines_match_the_fixture():
    from repojudge.core.parse import parse_file
    spans = {f.name.rsplit("::", 1)[-1]: f.start for f in parse_file(P, SRC.encode()).functions}
    assert spans == SIGNATURES


def test_replace_method_keeps_annotations_and_javadoc_and_indents_unindented_source():
    new = "public String getThing(long id) {\n    return thingService.find(id);\n}"
    patch = apply_edits(BLOBS, [{"op": "replace_method", "file": P, "method": "getThing", "start_line": 37,
                                 "new_source": new}])
    out = lines_of(patch.changes[P].after)
    i = out.index("    public String getThing(long id) {")
    assert out[i - 2:i] == ['    @GetMapping("things/{id}")', "    @EnforceAtLeastStudent"]
    assert out[i + 1:i + 3] == ["        return thingService.find(id);", "    }"]
    assert "            return \"none\";" not in out
    assert patch.files_json() == [{"path": P, "status": "modified", "added": 0, "removed": 3}]


def test_replace_method_accepts_llm_style_first_line_stripped_source():
    new = "public String getThing(long id) {\n        return \"x\";\n    }"   # copied from the file, first line stripped
    out = lines_of(apply_edits(BLOBS, [{"op": "replace_method", "file": P, "method": "getThing", "start_line": 37,
                                        "new_source": new}]).changes[P].after)
    i = out.index("    public String getThing(long id) {")
    assert out[i + 1:i + 3] == ['        return "x";', "    }"]


def test_replace_method_keeps_inline_annotation_on_signature_line():
    out = lines_of(apply_edits(BLOBS, [{"op": "replace_method", "file": P, "method": "count", "start_line": 49,
                                        "new_source": "public int count() {\n    return 1;\n}"}]).changes[P].after)
    assert "    @Override public int count() {" in out and "        return 1;" in out


def test_start_line_tolerance_and_constructor_and_qualified_name():
    near = apply_edits(BLOBS, [{"op": "delete_method", "file": P, "method": "helper", "start_line": 46}])
    assert b"helper" not in near.changes[P].after
    ctor = apply_edits(BLOBS, [{"op": "replace_method", "file": P, "method": "ThingResource.ThingResource",
                                "start_line": "26", "new_source": "public ThingResource(ThingService s) {\n    this.thingService = s;\n}"}])
    assert b"    public ThingResource(ThingService s) {\n        this.thingService = s;\n    }" in ctor.changes[P].after


def test_missing_method_error_names_the_methods_there():
    with pytest.raises(EditError) as e:
        apply_edits(BLOBS, [{"op": "delete_method", "file": P, "method": "nope", "start_line": 3}])
    assert e.value.edit_index == 0
    assert e.value.message == ("edit 1: no method 'nope' starting near line 3 in ThingResource.java; methods there: "
                               "ThingResource@26, getThing@37, helper@44, count@49")
    with pytest.raises(EditError, match=r"edit 1: no method 'helper' starting near line 50 .* starts at line\(s\) 44"):
        apply_edits(BLOBS, [{"op": "delete_method", "file": P, "method": "helper", "start_line": 50}])


def test_delete_method_removes_javadoc_annotations_and_one_blank_line():
    out = apply_edits(BLOBS, [{"op": "delete_method", "file": P, "method": "getThing", "start_line": 37}]).changes[P].after
    text = out.decode()
    assert "Gets a thing" not in text and "@GetMapping" not in text and "EnforceAtLeastStudent" not in text
    assert "        this.thingService = thingService;\n    }\n\n    private int helper(int x) {" in text


def test_delete_method_with_line_comment_and_inline_annotation():
    text = apply_edits(BLOBS, [{"op": "delete_method", "file": P, "method": "count", "start_line": 49}]).changes[P].after.decode()
    assert "count things" not in text and "@Override" not in text
    assert text.endswith("        return x + 1;\n    }\n}\n")


def test_delete_method_keeps_previous_member_without_blank_line():
    src = "package p;\n\nclass A {\n    @Value(\"x\")\n    private String a; // trailing\n    void f() {\n    }\n}\n"
    out = apply_edits({"A.java": src.encode()}, [{"op": "delete_method", "file": "A.java", "method": "f", "start_line": 6}])
    assert out.changes["A.java"].after.decode() == "package p;\n\nclass A {\n    @Value(\"x\")\n    private String a; // trailing\n}\n"


def test_add_members_fields_after_last_field_and_methods_before_class_end():
    patch = apply_edits(BLOBS, [
        {"op": "add_members", "file": P, "position": "fields", "source": "private final OtherService otherService;"},
        {"op": "add_members", "file": P, "position": "methods", "source": "private void a() {\n}"},
        {"op": "add_members", "file": P, "position": "methods", "source": "    private void b() {\n    }"}])
    text = patch.changes[P].after.decode()
    assert "    private final ThingService thingService;\n\n    private final OtherService otherService;\n\n    public ThingResource(" in text
    assert text.endswith("        return 0;\n    }\n\n    private void a() {\n    }\n\n    private void b() {\n    }\n}\n")


def test_add_members_fields_in_class_without_fields():
    src = "package p;\n\npublic class B {\n\n    void f() {\n    }\n}\n"
    out = apply_edits({"B.java": src.encode()}, [{"op": "add_members", "file": "B.java", "position": "fields",
                                                 "source": "private int n;"}]).changes["B.java"].after.decode()
    assert out == "package p;\n\npublic class B {\n\n    private int n;\n\n    void f() {\n    }\n}\n"


def test_imports_sorted_into_groups_duplicates_skipped_static_supported_and_removed():
    patch = apply_edits(BLOBS, [
        {"op": "add_imports", "file": P, "imports": ["java.util.Map", "java.util.List", "import de.app.service.OtherService;",
                                                     "static de.app.Constants.B"]},
        {"op": "remove_imports", "file": P, "imports": ["java.util.Objects", "org.springframework.web.bind.annotation.GetMapping"]}])
    head = patch.changes[P].after.decode().split("/**")[0]
    assert head == ("package de.app.web;\n\nimport static de.app.Constants.A;\nimport static de.app.Constants.B;\n\n"
                    "import java.util.List;\nimport java.util.Map;\n\n"
                    "import de.app.service.OtherService;\nimport de.app.service.ThingService;\n\n")


def test_remove_absent_import_is_an_error():
    with pytest.raises(EditError, match=r"edit 1: import 'java.util.Set' is not in ThingResource.java"):
        apply_edits(BLOBS, [{"op": "remove_imports", "file": P, "imports": ["java.util.Set"]}])


def test_multi_edit_uses_original_line_numbers_bottom_up():
    patch = apply_edits(BLOBS, [
        {"op": "delete_method", "file": P, "method": "ThingResource", "start_line": 26},
        {"op": "replace_method", "file": P, "method": "helper", "start_line": 44,
         "new_source": "private int helper(int x) {\n    return x;\n}"},
        {"op": "replace_method", "file": P, "method": "getThing", "start_line": 37,
         "new_source": "public String getThing(long id) {\n    return null;\n}"},
        {"op": "add_imports", "file": P, "imports": ["java.util.Set"]}])
    text = patch.changes[P].after.decode()
    assert "public ThingResource(" not in text and "        return x;\n" in text and "        return null;\n" in text
    assert "import java.util.Objects;\nimport java.util.Set;\n" in text


def test_overlapping_edits_are_rejected():
    with pytest.raises(EditError, match=r"edit 2 overlaps edit 1"):
        apply_edits(BLOBS, [
            {"op": "replace_method", "file": P, "method": "helper", "start_line": 44, "new_source": "int helper(int x) {\n}"},
            {"op": "delete_method", "file": P, "method": "helper", "start_line": 44}])


@pytest.mark.parametrize("edit, message", [
    ({"op": "rename", "file": P}, "unknown op 'rename'"),
    ({"op": "delete_method", "file": "/etc/passwd.java", "method": "a", "start_line": 1}, "unsafe path"),
    ({"op": "delete_method", "file": "src/../x.java", "method": "a", "start_line": 1}, "unsafe path"),
    ({"op": "delete_method", "file": "src\\x.java", "method": "a", "start_line": 1}, "unsafe path"),
    ({"op": "delete_method", "file": "pom.xml", "method": "a", "start_line": 1}, "only .java files"),
    ({"op": "delete_method", "file": "src/Missing.java", "method": "a", "start_line": 1}, "does not exist"),
    ({"op": "delete_method", "file": P, "method": "a b", "start_line": 1}, "not a Java method name"),
    ({"op": "delete_method", "file": P, "method": "helper", "start_line": True}, "positive integer"),
    ({"op": "delete_method", "file": P, "method": "helper", "start_line": 0}, ">= 1"),
    ({"op": "replace_method", "file": P, "method": "helper", "start_line": 44, "new_source": "@Override\nint helper() {}"},
     "not an annotation"),
    ({"op": "replace_method", "file": P, "method": "helper", "start_line": 44, "new_source": "/** x */ int helper() {}"},
     "not a comment"),
    ({"op": "replace_method", "file": P, "method": "helper", "start_line": 44, "new_source": "  "}, "non-empty"),
    ({"op": "add_members", "file": P, "position": "top", "source": "int x;"}, "'position'"),
    ({"op": "add_imports", "file": P, "imports": []}, "non-empty list"),
    ({"op": "add_imports", "file": P, "imports": ["List"]}, "not a qualified Java import"),
    ({"op": "create_file", "file": P, "source": "class X {}"}, "already exists"),
    ("not an object", "must be a JSON object"),
])
def test_invalid_edits_raise_precise_errors(edit, message):
    with pytest.raises(EditError, match=message) as e:
        apply_edits(BLOBS, [{"op": "add_imports", "file": P, "imports": ["java.util.Set"]}, edit])
    assert e.value.edit_index == 1 and e.value.message.startswith("edit 2: ")


def test_create_file_and_follow_up_edit_on_it():
    path = "src/main/java/de/app/service/NewService.java"
    patch = apply_edits(BLOBS, [
        {"op": "create_file", "file": path, "source": "package de.app.service;\n\npublic class NewService {\n\n    void a() {\n    }\n}"},
        {"op": "add_imports", "file": path, "imports": ["java.util.List"]}])
    assert patch.changes[path].status == "added" and patch.changes[path].before is None
    assert patch.changes[path].after == b"package de.app.service;\n\nimport java.util.List;\n\npublic class NewService {\n\n    void a() {\n    }\n}\n"
    assert "new file mode 100644\n--- /dev/null\n+++ b/" + path in patch.diff
    with pytest.raises(EditError, match="only .java"):
        apply_edits(BLOBS, [{"op": "create_file", "file": "src/x.kt", "source": "x"}])


def test_crlf_and_missing_final_newline_are_preserved():
    src = SRC.replace("\n", "\r\n").rstrip("\r\n").encode()
    patch = apply_edits({P: src}, [
        {"op": "replace_method", "file": P, "method": "helper", "start_line": 44, "new_source": "private int helper(int x) {\n    return 2;\n}"},
        {"op": "add_imports", "file": P, "imports": ["java.util.Set"]}])
    after = patch.changes[P].after
    assert after.count(b"\n") == after.count(b"\r\n") and not after.endswith(b"\n")
    assert b"        return 2;\r\n" in after and b"import java.util.Set;\r\n" in after


def test_no_op_edit_produces_an_empty_patch():
    src = "package p;\n\nclass A {\n    int f() {\n        return 1;\n    }\n}\n"
    patch = apply_edits({"A.java": src.encode()}, [{"op": "replace_method", "file": "A.java", "method": "f", "start_line": 4,
                                                    "new_source": "int f() {\n    return 1;\n}"}])
    assert patch.changes == {} and patch.diff == ""


def git(d, *args):
    return subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_diff_is_accepted_by_git_apply_check(tmp_path):
    crlf_path = "src/main/java/de/app/web/Crlf.java"
    gone = "src/main/java/de/app/web/Gone.java"
    blobs = {P: SRC.encode(), crlf_path: SRC.replace("\n", "\r\n").rstrip("\r\n").replace("ThingResource", "Crlf").encode(),
             gone: b"package de.app.web;\nclass Gone {}"}
    for path, data in blobs.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(data)
    git(tmp_path, "init", "-q")
    git(tmp_path, "-c", "core.autocrlf=false", "add", "-A")
    assert git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base").returncode == 0
    patch = apply_edits(blobs, [
        {"op": "replace_method", "file": P, "method": "getThing", "start_line": 37, "new_source": "public String getThing(long id) {\n    return null;\n}"},
        {"op": "delete_method", "file": P, "method": "count", "start_line": 49},
        {"op": "add_imports", "file": P, "imports": ["java.util.Set"]},
        {"op": "delete_method", "file": crlf_path, "method": "helper", "start_line": 44},
        {"op": "create_file", "file": "src/main/java/de/app/web/Fresh.java", "source": "package de.app.web;\n\nclass Fresh {\n}\n"}])
    changes = dict(patch.changes)
    changes[gone] = FileChange(gone, blobs[gone], None)
    diff = build_unified_diff(changes)
    assert diff.index(f"a/{P}") > diff.index("a/src/main/java/de/app/web/Fresh.java")   # sorted by path
    (tmp_path / "patch.diff").write_text(diff, newline="")
    check = git(tmp_path, "apply", "--check", "patch.diff")
    assert check.returncode == 0, check.stderr
    assert git(tmp_path, "apply", "patch.diff").returncode == 0
    for path, change in changes.items():
        assert (tmp_path / path).read_bytes() == change.after if change.after is not None else not (tmp_path / path).exists()


POM = """<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <artifactId>scim-model</artifactId>
  <dependencyManagement>
    <dependencies>
      <dependency>
        <groupId>org.x</groupId>
        <artifactId>managed</artifactId>
      </dependency>
    </dependencies>
  </dependencyManagement>
  <dependencies>
    <!-- <dependencies> in a comment -->
    <dependency>
      <groupId>org.keycloak</groupId>
      <artifactId>keycloak-core</artifactId>
    </dependency>
  </dependencies>
  <profiles>
    <profile>
      <dependencies>
      </dependencies>
    </profile>
  </profiles>
</project>
"""


def test_insert_maven_dependency_into_top_level_block():
    out = insert_maven_dependency(POM.encode(), "org.keycloak", "keycloak-server-spi-private", scope="provided").decode()
    assert out.count("keycloak-server-spi-private") == 1
    assert ("      <artifactId>keycloak-core</artifactId>\n    </dependency>\n    <dependency>\n"
            "      <groupId>org.keycloak</groupId>\n      <artifactId>keycloak-server-spi-private</artifactId>\n"
            "      <scope>provided</scope>\n    </dependency>\n  </dependencies>\n  <profiles>") in out
    with pytest.raises(EditError, match="already declares org.keycloak:keycloak-core"):
        insert_maven_dependency(POM.encode(), "org.keycloak", "keycloak-core")


def test_insert_maven_dependency_creates_missing_block_with_crlf():
    pom = "<project>\r\n    <artifactId>a</artifactId>\r\n    <build>\r\n    </build>\r\n</project>\r\n"
    out = insert_maven_dependency(pom.encode(), "g", "b", version="1.0").decode()
    assert out == ("<project>\r\n    <artifactId>a</artifactId>\r\n    <dependencies>\r\n        <dependency>\r\n"
                   "            <groupId>g</groupId>\r\n            <artifactId>b</artifactId>\r\n"
                   "            <version>1.0</version>\r\n        </dependency>\r\n    </dependencies>\r\n"
                   "    <build>\r\n    </build>\r\n</project>\r\n")
    with pytest.raises(EditError, match="not well-formed"):
        insert_maven_dependency(b"<project>", "g", "b")


# --- TypeScript (.ts / .tsx, n8n) --------------------------------------------------------------------------------

TS = "packages/cli/src/foo.service.ts"
TS_SRC = """import { A } from './a';
import type { B } from '../b';
import {
\tC,
\tD,
} from './cd';

/** Service doc */
@Service()
export class FooService {
\tprivate x: number = 1;

\tconstructor(private readonly a: A) {}

\t/** bar doc */
\t@Get('/x')
\tasync bar(y: string): Promise<void> {
\t\tconst t = `a ${y} } { b`;
\t\tif (y) { return; }
\t}

\tget baz(): number {
\t\treturn 1;
\t}
}

export function top(a: number): number {
\treturn a;
}

export const multi = async (
\ta: number,
): Promise<number> => {
\treturn a;
};
"""
TS_BLOBS = {TS: TS_SRC.encode()}


def ts_after(edits: list[dict]) -> str:
    return apply_edits(TS_BLOBS, edits).changes[TS].after.decode()


def test_ts_lizard_spans_match_the_fixture():
    spans = {fn.name: (fn.start, fn.end) for fn in parse_file(TS, TS_SRC.encode()).functions}
    assert spans["bar"] == (17, 20) and spans["get baz"] == (22, 24) and spans["top"] == (27, 29)
    assert spans["multi"] == (33, 35)          # lizard starts at `): ... =>`; we start at the `export const` line 31


def test_ts_delete_method_removes_jsdoc_and_decorator_and_template_braces_do_not_confuse_the_class():
    text = ts_after([{"op": "delete_method", "file": TS, "method": "FooService::bar", "start_line": 17},
                     {"op": "add_members", "file": TS, "position": "methods", "source": "qux(): void {\n\treturn;\n}"}])
    assert "bar doc" not in text and "@Get" not in text and "async bar" not in text
    assert "\tget baz(): number {\n\t\treturn 1;\n\t}\n\n\tqux(): void {\n\t\treturn;\n\t}\n}\n\nexport function top" in text


def test_ts_replace_getter_and_multiline_arrow_from_its_const_line():
    text = ts_after([{"op": "replace_method", "file": TS, "method": "get baz", "start_line": 22,
                      "new_source": "get baz(): number {\n\treturn 2;\n}"},
                     {"op": "replace_method", "file": TS, "method": "multi", "start_line": 31,
                      "new_source": "export const multi = async (a: number): Promise<number> => a;"}])
    assert "\tget baz(): number {\n\t\treturn 2;\n\t}" in text
    assert text.endswith("}\n\nexport const multi = async (a: number): Promise<number> => a;\n")


def test_ts_add_members_fields_and_module_end():
    text = ts_after([{"op": "add_members", "file": TS, "position": "fields", "source": "private y: string;"},
                     {"op": "add_members", "file": TS, "position": "module_end",
                      "source": "export interface Shape {\n\tsize: number;\n}"}])
    assert "\tprivate x: number = 1;\n\n\tprivate y: string;\n\n\tconstructor(" in text
    assert text.endswith("};\n\nexport interface Shape {\n\tsize: number;\n}\n")


def test_ts_imports_added_after_last_statement_deduped_and_removed_by_statement_name_or_module():
    text = ts_after([{"op": "add_imports", "file": TS, "imports": ["import { E } from './e';", 'import {A} from "./a"']},
                     {"op": "remove_imports", "file": TS, "imports": ["import type {B} from '../b'",
                                                                      {"from": "./cd", "name": "C"}]}])
    assert text.startswith("import { A } from './a';\nimport {\n\tD,\n} from './cd';\nimport { E } from './e';\n\n")
    text = ts_after([{"op": "remove_imports", "file": TS, "imports": [{"from": "./a"}]}])
    assert text.startswith("import type { B } from '../b';\n")


def test_ts_create_file_and_errors():
    patch = apply_edits(TS_BLOBS, [{"op": "create_file", "file": "src/view.tsx", "source": "export const x = 1;\n"},
                                   {"op": "add_imports", "file": "src/view.tsx", "imports": ["import { A } from './a';"]}])
    assert patch.changes["src/view.tsx"].after == b"import { A } from './a';\n\nexport const x = 1;\n"
    cases = [
        ({"op": "create_file", "file": "src/x.py", "source": "x = 1\n"}, "only .java files (or .ts / .tsx)"),
        ({"op": "replace_method", "file": TS, "method": "bar", "start_line": 17, "new_source": "@Get('/y')\nbar() {}"},
         "not a decorator"),
        ({"op": "add_imports", "file": TS, "imports": ["E"]}, "not a full TypeScript import statement"),
        ({"op": "remove_imports", "file": TS, "imports": ["import { Z } from './z';"]}, "is not in foo.service.ts"),
        ({"op": "remove_imports", "file": TS, "imports": [{"from": "./cd", "name": "Z"}]}, "'Z' from './cd'"),
        ({"op": "add_members", "file": TS, "position": "fields", "class": "Nope", "source": "a = 1;"},
         "no top-level class Nope"),
        ({"op": "add_members", "file": P, "position": "module_end", "source": "int a;"}, "must be \"fields\" or"),
    ]
    for edit, message in cases:
        with pytest.raises(EditError, match=re.escape(message)):
            apply_edits({**TS_BLOBS, **BLOBS}, [edit])


def test_ts_diff_is_accepted_by_git_apply_check(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / TS).parent.mkdir(parents=True)
    (tmp_path / TS).write_text(TS_SRC)
    patch = apply_edits(TS_BLOBS, [{"op": "delete_method", "file": TS, "method": "top", "start_line": 27},
                                   {"op": "add_imports", "file": TS, "imports": ["import { E } from './e';"]}])
    (tmp_path / "p.diff").write_text(patch.diff)
    subprocess.run(["git", "-C", str(tmp_path), "apply", "--check", "p.diff"], check=True)


# replace_class_header: add `implements X` to a class declaration

HEADER_JAVA = """package de.app;

/** Docs. */
@Service
@Lazy
public class Repo<T extends Comparable<T>>
        extends Base<T>
        implements Closeable { // keep me

    void f() {
    }
}
"""


def header_edit(file: str, cls: str, header: str) -> dict:
    return {"op": "replace_class_header", "file": file, "class": cls, "new_header": header}


def after_header(file: str, src: str, edits: list[dict]) -> str:
    return apply_edits({file: src.encode()}, edits).changes[file].after.decode()


def test_class_header_java_multiline_generics_keeps_annotations_and_comment():
    out = after_header("Repo.java", HEADER_JAVA, [
        header_edit("Repo.java", "Repo", "public class Repo<T extends Comparable<T>>\n        extends Base<T>\n"
                                         "        implements Closeable, RepoApi<T> {"),
        {"op": "add_members", "file": "Repo.java", "position": "fields", "source": "private int n;"}])
    assert "/** Docs. */\n@Service\n@Lazy\npublic class Repo<T extends Comparable<T>>\n        extends Base<T>\n" \
           "        implements Closeable, RepoApi<T> { // keep me\n" in out
    assert "private int n;" in out and "    void f() {\n    }\n}\n" in out


def test_class_header_ts_export_class_and_nested_java_class():
    src = "import { A } from './a';\n\n@Service()\nexport class FooService {\n\tx = 1;\n}\n"
    out = after_header("foo.service.ts", src, [header_edit("foo.service.ts", "FooService",
                                                           "export class FooService implements FooApi {")])
    assert out == "import { A } from './a';\n\n@Service()\nexport class FooService implements FooApi {\n\tx = 1;\n}\n"
    nested = "class Outer {\n    static class Inner {\n    }\n}\n"
    out = after_header("Outer.java", nested, [header_edit("Outer.java", "Inner", "static class Inner implements X {")])
    assert out == "class Outer {\n    static class Inner implements X {\n    }\n}\n"


def test_class_header_errors():
    blobs = {"Repo.java": HEADER_JAVA.encode()}
    cases = [(header_edit("Repo.java", "Repo", "public class Other implements X {"), "same class / interface"),
             (header_edit("Repo.java", "Repo", "public class Repo implements X"), "end with"),
             (header_edit("Repo.java", "Repo", "@Service public class Repo {"), "not an annotation"),
             (header_edit("Repo.java", "Missing", "class Missing {"), "no class / interface / enum / record 'Missing'"),
             ({"op": "replace_class_header", "file": "Repo.java", "new_header": "class Repo {"}, "'class' must name")]
    for edit, message in cases:
        with pytest.raises(EditError, match=re.escape(message)):
            apply_edits(blobs, [edit])
    with pytest.raises(EditError, match="overlaps"):
        apply_edits(blobs, [header_edit("Repo.java", "Repo", "public class Repo {"),
                            header_edit("Repo.java", "Repo", "class Repo {")])


FIELD_SRC = b"""package a;

public class A {

    private static final Logger log = LoggerFactory.getLogger(A.class);

    @Value("${x}")
    private String name;

    private final UserRepository userRepository;

    public A(UserRepository userRepository) {
        this.userRepository = userRepository;
    }
}
"""


def test_replace_and_delete_method_work_on_a_field_declaration():
    from repojudge.judge.patch_apply import apply_edits
    patch = apply_edits({"A.java": FIELD_SRC}, [
        dict(op="delete_method", file="A.java", method="log", start_line=5),
        dict(op="delete_method", file="A.java", method="name", start_line=8),
        dict(op="replace_method", file="A.java", method="userRepository", start_line=10,
             new_source="private final UserLookup userRepository;")])
    after = patch.changes["A.java"].after.decode()
    assert "Logger log" not in after and "@Value" not in after and "String name" not in after
    assert "    private final UserLookup userRepository;\n" in after and "this.userRepository = userRepository;" in after


def test_typescript_interface_header_can_be_replaced():
    from repojudge.judge.patch_apply import apply_edits
    src = b"export interface Settings {\n  a: string;\n}\n"
    patch = apply_edits({"s.ts": src}, [dict(op="replace_class_header", file="s.ts", **{
        "class": "Settings", "new_header": "export interface Settings extends Contract {"})])
    assert patch.changes["s.ts"].after.decode().startswith("export interface Settings extends Contract {")


def test_typescript_module_declarations_and_barrel_reexports_can_be_edited():
    from repojudge.judge.patch_apply import apply_edits
    src = (b"import { z } from 'zod';\n\nexport const SEV = {\n  a: 1,\n} as const;\n\nexport type Role =\n  | 'a'\n"
           b"  | 'b';\n\nexport function keep() { return 1; }\n")
    idx = b"export * from './schemas/mcp.schema';\nexport { a } from './schemas/user.schema';\nexport * from './other';\n"
    patch = apply_edits({"s.ts": src, "index.ts": idx}, [
        dict(op="delete_method", file="s.ts", method="SEV", start_line=3),
        dict(op="replace_method", file="s.ts", method="Role", start_line=7, new_source="export type Role = 'a';"),
        dict(op="remove_imports", file="index.ts", imports=[{"from": "./schemas/mcp.schema"}, {"from": "./schemas/user.schema"}])])
    after = patch.changes["s.ts"].after.decode()
    assert "SEV" not in after and "export type Role = 'a';\n\nexport function keep()" in after
    assert patch.changes["index.ts"].after.decode() == "export * from './other';\n"


def test_neighbouring_deletions_share_their_blank_line_without_an_overlap_error():
    from repojudge.judge.patch_apply import apply_edits
    src = b"// a\nexport const A = 1;\n\n// b\nexport const B = 2;\nexport const C = 3;\n"
    patch = apply_edits({"m.ts": src}, [dict(op="delete_method", file="m.ts", method="A", start_line=2),
                                        dict(op="delete_method", file="m.ts", method="B", start_line=5)])
    assert patch.changes["m.ts"].after.decode() == "export const C = 3;\n"


def test_remove_imports_matches_a_static_import_named_without_static():
    from repojudge.judge.patch_apply import apply_edits
    src = b"package a;\n\nimport static a.C.X;\n\nimport a.B;\n\nclass A { int y = X; }\n"
    patch = apply_edits({"A.java": src}, [dict(op="remove_imports", file="A.java", imports=["a.C.X"])])
    assert "import static a.C.X;" not in patch.changes["A.java"].after.decode()
