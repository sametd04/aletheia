import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

import org.eclipse.jdt.core.JavaCore;
import org.eclipse.jdt.core.compiler.IProblem;
import org.eclipse.jdt.core.dom.*;

/**
 * Source-level compile of a few Java units before and after a patch with Eclipse JDT binding resolution: no build, no
 * library jars (the JDK of the running VM is the boot class path). Fix Proof gate G5 compares the error lists.
 *
 * Usage: java -Xmx4g -cp <dir>:DesigniteJava.jar DiffCompile --request FILE --out FILE [--compliance VERSION]
 * Request: UTF-8 text, one entry per line, tab separated (paths are absolute):
 *   root  TAB side TAB dir            source root; lookup order = line order (an overlay root listed first shadows)
 *   unit  TAB side TAB name TAB file  compile this file; `name` (repo-relative path) is the key in the output
 * side is "before" or "after". Each side is one JDT batch (createASTs) with its own source path. Only errors are
 * written (warnings are not compile failures); the per-unit problem cap (JDT default 100) is lifted.
 * Output: one JSON object
 *   {"tool": VERSION, "compliance": "..", "sides": {"before": {"seconds": s, "units": {name: [problem, ..]}}, "after": ..}}
 *   problem = {"id": n, "line": n, "message": "..", "error": bool, "missing_hierarchy": bool}
 *   missing_hierarchy: an "undefined method / field / name" problem whose receiver type has a supertype that cannot be
 *   resolved (a library type: no jars on the class path), so the member may well exist at build time; or "No exception
 *   of type X can be thrown" where X extends such a library type.
 */
public class DiffCompile {

    static final String VERSION = "jdt-check 1";
    static final String[] SIDES = { "before", "after" };
    static final Set<Integer> UNDEFINED_MEMBER = new HashSet<>(Arrays.asList(
            IProblem.UndefinedMethod, IProblem.UndefinedField, IProblem.UndefinedName, IProblem.UndefinedConstructor,
            IProblem.ParameterMismatch));

    static final class Side {
        final List<String> roots = new ArrayList<>();
        final Map<String, String> unitNameOfFile = new LinkedHashMap<>();
        final Map<String, List<String>> problemsOfUnit = new LinkedHashMap<>();
        double seconds;
    }

    public static void main(String[] args) throws Exception {
        Map<String, String> opt = parseArgs(args);
        String compliance = opt.getOrDefault("--compliance", JavaCore.latestSupportedJavaVersion());
        Map<String, Side> sides = readRequest(Paths.get(opt.get("--request")));
        for (String name : SIDES) compileSide(sides.get(name), compliance);
        Files.writeString(Paths.get(opt.get("--out")), buildJson(sides, compliance), StandardCharsets.UTF_8);
    }

    static Map<String, String> parseArgs(String[] args) {
        Map<String, String> opt = new LinkedHashMap<>();
        for (int i = 0; i + 1 < args.length; i += 2) opt.put(args[i], args[i + 1]);
        if (!opt.containsKey("--request") || !opt.containsKey("--out")) {
            System.err.println("usage: DiffCompile --request FILE --out FILE [--compliance VERSION]");
            System.exit(2);
        }
        return opt;
    }

    static Map<String, Side> readRequest(Path request) throws IOException {
        Map<String, Side> sides = new LinkedHashMap<>();
        for (String s : SIDES) sides.put(s, new Side());
        for (String line : Files.readAllLines(request, StandardCharsets.UTF_8)) {
            if (line.isBlank()) continue;
            String[] f = line.split("\t", -1);
            Side side = sides.get(f[1]);
            if (side == null) throw new IllegalArgumentException("unknown side: " + f[1]);
            if (f[0].equals("root")) side.roots.add(f[2]);
            else if (f[0].equals("unit")) side.unitNameOfFile.put(Paths.get(f[3]).toAbsolutePath().normalize().toString(), f[2]);
            else throw new IllegalArgumentException("unknown entry: " + f[0]);
        }
        return sides;
    }

    static void compileSide(Side side, String compliance) {
        long t0 = System.nanoTime();
        for (String name : side.unitNameOfFile.values()) side.problemsOfUnit.put(name, new ArrayList<>());
        if (!side.unitNameOfFile.isEmpty()) {
            ASTParser parser = buildParser(side.roots, compliance);
            String[] files = side.unitNameOfFile.keySet().toArray(new String[0]);
            String[] enc = new String[files.length];
            Arrays.fill(enc, "UTF-8");
            parser.createASTs(files, enc, new String[0], new FileASTRequestor() {
                @Override
                public void acceptAST(String sourceFilePath, CompilationUnit cu) {
                    String key = Paths.get(sourceFilePath).toAbsolutePath().normalize().toString();
                    List<String> out = side.problemsOfUnit.get(side.unitNameOfFile.get(key));
                    for (IProblem p : cu.getProblems()) if (p.isError()) out.add(problemJson(p, cu));
                }
            }, null);
        }
        side.seconds = (System.nanoTime() - t0) / 1e9;
    }

    static ASTParser buildParser(List<String> roots, String compliance) {
        ASTParser parser = ASTParser.newParser(AST.getJLSLatest());
        parser.setKind(ASTParser.K_COMPILATION_UNIT);
        parser.setResolveBindings(true);
        parser.setBindingsRecovery(true);
        parser.setStatementsRecovery(true);
        Map<String, String> opts = JavaCore.getOptions();
        JavaCore.setComplianceOptions(compliance, opts);
        opts.put(JavaCore.COMPILER_PB_ENABLE_PREVIEW_FEATURES, JavaCore.ENABLED);
        opts.put(JavaCore.COMPILER_PB_REPORT_PREVIEW_FEATURES, JavaCore.IGNORE);
        opts.put(JavaCore.COMPILER_PB_MAX_PER_UNIT, String.valueOf(Integer.MAX_VALUE));   // default 100 hides new errors
        parser.setCompilerOptions(opts);
        String[] rootArr = roots.toArray(new String[0]);
        String[] rootEnc = new String[rootArr.length];
        Arrays.fill(rootEnc, "UTF-8");
        parser.setEnvironment(new String[0], rootArr, rootEnc, true);
        return parser;
    }

    static String problemJson(IProblem p, CompilationUnit cu) {
        boolean missing = (UNDEFINED_MEMBER.contains(p.getID()) && hasUnresolvedSupertype(receiverTypeAt(cu, p)))
                || (p.getID() == IProblem.CannotThrowType && hasUnresolvedSupertype(thrownTypeAt(cu, p)));
        return "{\"id\":" + p.getID() + ",\"line\":" + p.getSourceLineNumber() + ",\"message\":" + q(p.getMessage())
                + ",\"error\":" + p.isError() + ",\"missing_hierarchy\":" + missing + "}";
    }

    /** The type the undefined member was looked up in: the receiver expression's type, else the enclosing type. */
    static ITypeBinding receiverTypeAt(CompilationUnit cu, IProblem p) {
        int start = p.getSourceStart(), length = Math.max(0, p.getSourceEnd() - start + 1);
        ASTNode node = NodeFinder.perform(cu, start, length);
        for (ASTNode n = node; n != null; n = n.getParent()) {
            if (n instanceof MethodInvocation mi) return mi.getExpression() != null ? mi.getExpression().resolveTypeBinding() : enclosingType(mi);
            if (n instanceof FieldAccess fa) return fa.getExpression().resolveTypeBinding();
            if (n instanceof QualifiedName qn) return qn.getQualifier().resolveTypeBinding();
            if (n instanceof SuperMethodInvocation smi) { ITypeBinding t = enclosingType(smi); return t == null ? null : t.getSuperclass(); }
            if (n instanceof ClassInstanceCreation cic) return cic.getType().resolveBinding();
            if (n instanceof SimpleName && n.getParent() instanceof Block) return enclosingType(n);
            if (n instanceof Statement || n instanceof BodyDeclaration) return enclosingType(n);
        }
        return null;
    }

    /** The type named where "No exception of type X can be thrown" is reported (throws clause, throw, catch). */
    static ITypeBinding thrownTypeAt(CompilationUnit cu, IProblem p) {
        int start = p.getSourceStart(), length = Math.max(0, p.getSourceEnd() - start + 1);
        for (ASTNode n = NodeFinder.perform(cu, start, length); n != null; n = n.getParent()) {
            if (n instanceof Type t) return t.resolveBinding();
            if (n instanceof Name nm) return nm.resolveTypeBinding();
            if (n instanceof Expression e) return e.resolveTypeBinding();
            if (n instanceof Statement || n instanceof BodyDeclaration) return null;
        }
        return null;
    }

    static ITypeBinding enclosingType(ASTNode n) {
        for (ASTNode c = n; c != null; c = c.getParent()) {
            if (c instanceof AbstractTypeDeclaration td) return td.resolveBinding();
            if (c instanceof AnonymousClassDeclaration ad) return ad.resolveBinding();
        }
        return null;
    }

    /** True when some supertype (transitively) is recovered / missing, i.e. declared in a library that is not here. */
    static boolean hasUnresolvedSupertype(ITypeBinding t) {
        return hasUnresolvedSupertype(t, new HashSet<>(), 0);
    }

    static boolean hasUnresolvedSupertype(ITypeBinding t, Set<String> seen, int depth) {
        if (t == null || depth > 20) return false;
        if (t.isRecovered()) return true;
        ITypeBinding erased = t.getErasure() != null ? t.getErasure() : t;
        if (!seen.add(erased.getKey())) return false;
        if (hasUnresolvedSupertype(erased.getSuperclass(), seen, depth + 1)) return true;
        for (ITypeBinding i : erased.getInterfaces()) if (hasUnresolvedSupertype(i, seen, depth + 1)) return true;
        return false;
    }

    static String buildJson(Map<String, Side> sides, String compliance) {
        StringBuilder sb = new StringBuilder();
        sb.append("{\"tool\":").append(q(VERSION)).append(",\"compliance\":").append(q(compliance)).append(",\"sides\":{");
        int i = 0;
        for (Map.Entry<String, Side> e : sides.entrySet()) {
            if (i++ > 0) sb.append(',');
            Side s = e.getValue();
            sb.append(q(e.getKey())).append(":{\"seconds\":").append(String.format(java.util.Locale.ROOT, "%.2f", s.seconds));
            sb.append(",\"units\":{");
            int j = 0;
            for (Map.Entry<String, List<String>> u : s.problemsOfUnit.entrySet()) {
                if (j++ > 0) sb.append(',');
                sb.append(q(u.getKey())).append(":[").append(String.join(",", u.getValue())).append(']');
            }
            sb.append("}}");
        }
        return sb.append("}}").toString();
    }

    static String q(String s) {
        StringBuilder sb = new StringBuilder("\"");
        for (char c : (s == null ? "" : s).toCharArray()) {
            switch (c) {
                case '"' -> sb.append("\\\"");
                case '\\' -> sb.append("\\\\");
                case '\n' -> sb.append("\\n");
                case '\r' -> sb.append("\\r");
                case '\t' -> sb.append("\\t");
                default -> {
                    if (c < 0x20) sb.append(String.format("\\u%04x", (int) c));
                    else sb.append(c);
                }
            }
        }
        return sb.append('"').toString();
    }
}
