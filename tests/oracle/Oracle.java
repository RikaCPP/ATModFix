import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

import net.fabricmc.loader.api.Version;
import net.fabricmc.loader.api.VersionParsingException;
import net.fabricmc.loader.api.metadata.version.VersionPredicate;
import org.apache.maven.artifact.versioning.ComparableVersion;
import org.apache.maven.artifact.versioning.DefaultArtifactVersion;
import org.apache.maven.artifact.versioning.VersionRange;

/**
 * Referenz-Orakel: beantwortet Versionsfragen mit den ORIGINAL-Bibliotheken
 * (maven-artifact 3.8.5 wie in Forge 1.20.1, fabric-loader 0.18.2).
 *
 * Eingabe (stdin, Tab-getrennt, eine Frage pro Zeile):
 *   MC  a  b          -> Vergleich zweier Maven-Versionen (-1/0/1)
 *   MR  spec  v       -> Maven VersionRange.containsVersion (true/false/ERR)
 *   FC  a  b          -> Vergleich zweier Fabric-Versionen
 *   FR  spec  v       -> Fabric VersionPredicate.test (spec = ein Predicate-String)
 */
public class Oracle {
    public static void main(String[] args) throws Exception {
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        StringBuilder out = new StringBuilder();
        String line;
        while ((line = in.readLine()) != null) {
            String[] p = line.split("\t", -1);
            String r;
            try {
                switch (p[0]) {
                    case "MC" -> r = Integer.toString(Integer.signum(new ComparableVersion(p[1]).compareTo(new ComparableVersion(p[2]))));
                    case "MR" -> r = Boolean.toString(VersionRange.createFromVersionSpec(p[1]).containsVersion(new DefaultArtifactVersion(p[2])));
                    case "FC" -> r = Integer.toString(Integer.signum(Version.parse(p[1]).compareTo(Version.parse(p[2]))));
                    case "FR" -> r = Boolean.toString(VersionPredicate.parse(p[1]).test(Version.parse(p[2])));
                    default -> r = "BADCMD";
                }
            } catch (VersionParsingException | org.apache.maven.artifact.versioning.InvalidVersionSpecificationException e) {
                r = "ERR";
            } catch (RuntimeException e) {
                r = "EXC:" + e.getClass().getSimpleName();
            }
            out.append(r).append('\n');
        }
        System.out.print(out);
    }
}
