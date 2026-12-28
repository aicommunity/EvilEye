using System;
using System.Collections.Generic;
using System.IO.Compression;
using System.IO;
using System.Reflection;
using System.Text;
using System.Threading;

namespace EvilEye.Setup
{
    internal sealed class ArtifactPart
    {
        public string File;
        public string Sha256;
        public string Url;
        public long Size;

        public static ArtifactPart From(IDictionary<string, object> value)
        {
            var part = new ArtifactPart
            {
                File = Json.Str(value, "file"),
                Sha256 = Json.Str(value, "sha256").ToLowerInvariant(),
                Url = Json.Str(value, "url"),
                Size = Json.Long(value, "size"),
            };
            ValidateRelative(part.File);
            if (part.Size <= 0 || part.Sha256.Length != 64)
                throw new InvalidDataException("Некорректное описание части комплекта: " + part.File);
            return part;
        }

        internal static void ValidateRelative(string value)
        {
            if (string.IsNullOrWhiteSpace(value) || Path.IsPathRooted(value) || value.IndexOf(':') >= 0)
                throw new InvalidDataException("Недопустимый относительный путь в манифесте: " + value);
            string normalized = value.Replace('/', '\\');
            foreach (string segment in normalized.Split('\\'))
                if (segment == ".." || segment == "." || segment.Length == 0)
                    throw new InvalidDataException("Недопустимый путь с обходом каталога в манифесте: " + value);
        }
    }

    internal sealed class Artifact
    {
        public string Id;
        public string Kind;
        public string File;
        public string Sha256;
        public string EmbeddedBundle;
        public string EmbeddedEntry;
        public long Size;
        public readonly List<string> Profiles = new List<string>();
        public readonly List<string> Sources = new List<string>();
        public readonly List<ArtifactPart> FullParts = new List<ArtifactPart>();
        public readonly List<ArtifactPart> MirrorParts = new List<ArtifactPart>();

        public static Artifact From(IDictionary<string, object> value)
        {
            var artifact = new Artifact
            {
                Id = Json.Str(value, "id"),
                Kind = Json.Str(value, "kind"),
                File = Json.Str(value, "file"),
                Sha256 = Json.Str(value, "sha256").ToLowerInvariant(),
                EmbeddedBundle = Json.Str(value, "embedded_bundle"),
                EmbeddedEntry = Json.Str(value, "embedded_entry"),
                Size = Json.Long(value, "size"),
            };
            ArtifactPart.ValidateRelative(artifact.File);
            artifact.Profiles.AddRange(Json.Strings(value, "profiles"));
            artifact.Sources.AddRange(Json.Strings(value, "sources"));
            if (string.IsNullOrWhiteSpace(artifact.EmbeddedBundle) != string.IsNullOrWhiteSpace(artifact.EmbeddedEntry))
                throw new InvalidDataException("Неполное описание встроенного артефакта: " + artifact.File);
            if (!string.IsNullOrWhiteSpace(artifact.EmbeddedBundle))
            {
                if (!string.Equals(artifact.EmbeddedBundle, "lite-payload.zip", StringComparison.Ordinal))
                    throw new InvalidDataException("Неизвестный встроенный комплект: " + artifact.EmbeddedBundle);
                ArtifactPart.ValidateRelative(artifact.EmbeddedEntry);
            }
            if (artifact.Id.Length == 0 || artifact.Kind.Length == 0 || artifact.Size <= 0 || artifact.Sha256.Length != 64)
                throw new InvalidDataException("Некорректное описание артефакта: " + artifact.File);
            foreach (var part in Json.List(value, "full_parts")) artifact.FullParts.Add(ArtifactPart.From(part));
            foreach (var part in Json.List(value, "mirror_parts")) artifact.MirrorParts.Add(ArtifactPart.From(part));
            return artifact;
        }
    }

    /// <summary>Embedded manifest and small Lite fallback payload; large files remain network or Full parts.</summary>
    internal sealed class Payload : IDisposable
    {
        readonly IDictionary<string, object> manifest;
        readonly Dictionary<string, Artifact> byId = new Dictionary<string, Artifact>(StringComparer.Ordinal);
        public readonly string Version;
        public readonly string BuildId;
        public readonly string DistributionType;
        public readonly string PythonVersion;
        public readonly string PythonAbi;
        public readonly string Architecture;
        public readonly string ReleasePage;
        public readonly string MirrorBase;
        public readonly string SetupDirectory;

        public bool IsFull { get { return string.Equals(DistributionType, "full", StringComparison.OrdinalIgnoreCase); } }

        public Payload()
        {
            SetupDirectory = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
            string json;
            using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.json"))
            {
                if (stream == null) throw new InvalidOperationException("В установщике отсутствует payload.json.");
                using (var reader = new StreamReader(stream, Encoding.UTF8)) json = reader.ReadToEnd();
            }
            manifest = Json.Parse(json);
            if (Json.Long(manifest, "schema_version") != 1 || Json.Long(manifest, "manifest_protocol") != 1)
                throw new InvalidDataException("Версия манифеста установщика не поддерживается.");
            Version = Json.Str(manifest, "version");
            BuildId = Json.Str(manifest, "build_id");
            DistributionType = Json.Str(manifest, "distribution_type");
            var python = Json.Obj(manifest, "python");
            PythonVersion = Json.Str(python, "version");
            PythonAbi = Json.Str(python, "abi");
            Architecture = Json.Str(manifest, "architecture");
            var release = Json.Obj(manifest, "release");
            ReleasePage = Json.Str(release, "page");
            MirrorBase = Json.Str(release, "mirror_base");
            if (DistributionType != "full" && DistributionType != "lite")
                throw new InvalidDataException("В манифесте указана неизвестная разновидность установщика.");
            if (string.IsNullOrWhiteSpace(Version) || PythonAbi != "cp311" || Architecture != "win-x64")
                throw new InvalidDataException("Манифест не соответствует Windows x64 CPython 3.11.");
            foreach (var item in Json.List(manifest, "artifacts"))
            {
                var artifact = Artifact.From(item);
                if (byId.ContainsKey(artifact.Id)) throw new InvalidDataException("Повтор ID артефакта: " + artifact.Id);
                byId.Add(artifact.Id, artifact);
            }
            if (byId.Count == 0) throw new InvalidDataException("Манифест не содержит файлов для установки.");
        }

        /// <summary>Клиентский установщик содержит только профиль client, полный — только профили всей системы и клиента.</summary>
        public bool HasProfile(string profile)
        {
            return Json.Obj(Json.Obj(manifest, "profiles"), profile) != null;
        }

        public bool ClientOnly { get { return !HasProfile("cpu") && !HasProfile("cuda"); } }

        public List<Artifact> ArtifactsFor(string profile)
        {
            if (!HasProfile(profile)) throw new ArgumentException("В этом установщике нет профиля " + profile);
            var result = new List<Artifact>();
            foreach (var artifact in byId.Values)
                if (artifact.Profiles.Contains("common") || artifact.Profiles.Contains(profile)) result.Add(artifact);
            return result;
        }

        public Artifact Get(string id)
        {
            Artifact value;
            if (!byId.TryGetValue(id, out value)) throw new FileNotFoundException("В манифесте нет артефакта " + id);
            return value;
        }

        public Artifact ByKind(string kind)
        {
            foreach (var artifact in byId.Values)
                if (string.Equals(artifact.Kind, kind, StringComparison.OrdinalIgnoreCase)) return artifact;
            throw new FileNotFoundException("В манифесте нет артефакта типа " + kind);
        }

        public IDictionary<string, object> Profile(string profile)
        {
            return Json.Obj(Json.Obj(manifest, "profiles"), profile);
        }

        public int MaxWheelMemberPathChars(string profile)
        {
            return (int)Json.Long(Profile(profile), "max_wheel_member_path_chars");
        }

        public string LockFile(string profile)
        {
            var value = Json.Obj(Profile(profile), "lock");
            string name = Json.Str(value, "file");
            ArtifactPart.ValidateRelative(name);
            return name;
        }

        public void ExtractResource(string resourceName, string destination)
        {
            using (var input = Assembly.GetExecutingAssembly().GetManifestResourceStream(resourceName))
            {
                if (input == null) throw new FileNotFoundException("В установщике нет ресурса " + resourceName);
                Directory.CreateDirectory(Path.GetDirectoryName(destination));
                using (var output = File.Create(destination)) input.CopyTo(output, 1 << 20);
            }
        }

        public void ExtractEmbeddedArtifact(Artifact artifact, string destination, CancellationToken cancel)
        {
            if (artifact == null || string.IsNullOrWhiteSpace(artifact.EmbeddedBundle) ||
                string.IsNullOrWhiteSpace(artifact.EmbeddedEntry))
                throw new InvalidDataException("Артефакт не имеет встроенного ресурса.");

            string temporary = destination + ".embedded";
            try
            {
                using (var bundle = Assembly.GetExecutingAssembly().GetManifestResourceStream(artifact.EmbeddedBundle))
                {
                    if (bundle == null)
                        throw new FileNotFoundException("В установщике отсутствует ресурс " + artifact.EmbeddedBundle);
                    using (var archive = new ZipArchive(bundle, ZipArchiveMode.Read, false))
                    {
                        var entry = archive.GetEntry(artifact.EmbeddedEntry);
                        if (entry == null || entry.Length != artifact.Size)
                            throw new InvalidDataException("Встроенный артефакт не совпадает с манифестом: " + artifact.File);
                        Directory.CreateDirectory(Path.GetDirectoryName(destination));
                        using (var input = entry.Open())
                        using (var output = new FileStream(temporary, FileMode.Create, FileAccess.Write, FileShare.None))
                        {
                            var buffer = new byte[1 << 20];
                            long copied = 0;
                            int read;
                            while ((read = input.Read(buffer, 0, buffer.Length)) > 0)
                            {
                                cancel.ThrowIfCancellationRequested();
                                copied += read;
                                if (copied > artifact.Size)
                                    throw new InvalidDataException("Встроенный артефакт превышает размер из манифеста: " + artifact.File);
                                output.Write(buffer, 0, read);
                            }
                            output.Flush(true);
                        }
                    }
                }

                var info = new FileInfo(temporary);
                if (info.Length != artifact.Size ||
                    !string.Equals(Downloader.Sha256(temporary), artifact.Sha256, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidDataException("SHA-256 встроенного артефакта не совпадает: " + artifact.File);
                if (File.Exists(destination)) File.Delete(destination);
                File.Move(temporary, destination);
            }
            catch
            {
                try { if (File.Exists(temporary)) File.Delete(temporary); } catch (IOException) { }
                throw;
            }
        }

        public void Dispose() { }
    }
}
