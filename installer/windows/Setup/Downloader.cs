using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Security.Cryptography;
using System.Threading;

namespace EvilEye.Setup
{
    /// <summary>Не удалось получить файл ни из одного источника.</summary>
    internal sealed class DownloadFailedException : Exception
    {
        public DownloadFailedException(string message) : base(message) { }
    }

    /// <summary>
    /// Скачивание с проверкой SHA-256: системный прокси Windows, повторные попытки,
    /// докачка с места обрыва (файл .part), кэш в %LOCALAPPDATA%\EvilEye\cache.
    /// </summary>
    internal static class Downloader
    {
        public static readonly string CacheDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "EvilEye", "installer-cache");

        static Downloader()
        {
            // TLS 1.2 (и 1.3, где есть) — PyPI и GitHub другого не принимают
            ServicePointManager.SecurityProtocol = SecurityProtocolType.SystemDefault;
            if (WebRequest.DefaultWebProxy != null) WebRequest.DefaultWebProxy.Credentials = CredentialCache.DefaultCredentials;
        }

        public static string Sha256(string path)
        {
            using (var sha = SHA256.Create())
            using (var f = File.OpenRead(path))
                return BitConverter.ToString(sha.ComputeHash(f)).Replace("-", "").ToLowerInvariant();
        }

        /// <summary>Проверить, отвечает ли адрес (короткий запрос HEAD).</summary>
        public static bool Reachable(string url, int timeoutMs, out string error)
        {
            error = null;
            try
            {
                var req = (HttpWebRequest)WebRequest.Create(url);
                req.Method = "HEAD";
                req.Timeout = timeoutMs;
                req.AllowAutoRedirect = true;
                req.UserAgent = "EvilEyeSetup";
                using (var resp = (HttpWebResponse)req.GetResponse())
                    return (int)resp.StatusCode < 400;
            }
            catch (WebException e)
            {
                var r = e.Response as HttpWebResponse;
                error = r != null ? ((int)r.StatusCode + " " + r.StatusDescription) : e.Message;
                return false;
            }
            catch (Exception e)
            {
                error = e.Message;
                return false;
            }
        }

        /// <summary>
        /// Скачать файл по одному из адресов в dest и проверить SHA-256.
        /// progress(получено, всего). Бросает DownloadFailedException со списком причин.
        /// </summary>
        public static void Fetch(IList<string> urls, string sha256, long size, string dest,
                                 Action<string> log, Action<long, long> progress, CancellationToken cancel)
        {
            var reasons = new List<string>();
            foreach (string url in urls)
            {
                for (int attempt = 1; attempt <= 3; attempt++)
                {
                    cancel.ThrowIfCancellationRequested();
                    try
                    {
                        if (log != null) log("Скачиваю " + url + (attempt > 1 ? " (попытка " + attempt + ")" : ""));
                        DownloadTo(url, dest + ".part", size, progress, cancel);
                        string got = Sha256(dest + ".part");
                        if (sha256 != null && got != sha256)
                        {
                            File.Delete(dest + ".part");
                            reasons.Add(url + ": контрольная сумма не совпала (файл повреждён или подменён)");
                            break;          // повтор с того же адреса не поможет
                        }
                        if (File.Exists(dest)) File.Delete(dest);
                        File.Move(dest + ".part", dest);
                        return;
                    }
                    catch (OperationCanceledException) { throw; }
                    catch (Exception e)
                    {
                        string why = e is WebException ? Describe((WebException)e) : e.Message;
                        if (log != null) log("  не удалось: " + why);
                        if (attempt == 3) reasons.Add(url + ": " + why);
                        else Thread.Sleep(1500 * attempt);
                    }
                }
            }
            throw new DownloadFailedException(string.Join("\n", reasons));
        }

        static string Describe(WebException e)
        {
            var r = e.Response as HttpWebResponse;
            if (r != null) return "сервер ответил " + (int)r.StatusCode + " " + r.StatusDescription;
            switch (e.Status)
            {
                case WebExceptionStatus.NameResolutionFailure: return "адрес не найден (нет интернета или DNS)";
                case WebExceptionStatus.ProxyNameResolutionFailure: return "прокси не найден";
                case WebExceptionStatus.Timeout: return "сервер не ответил вовремя";
                case WebExceptionStatus.ConnectFailure: return "нет соединения с сервером";
                case WebExceptionStatus.TrustFailure:
                case WebExceptionStatus.SecureChannelFailure: return "не удалось установить защищённое соединение";
                default: return e.Message;
            }
        }

        static void DownloadTo(string url, string part, long size, Action<long, long> progress, CancellationToken cancel)
        {
            long have = File.Exists(part) ? new FileInfo(part).Length : 0;
            if (size > 0 && have >= size) { File.Delete(part); have = 0; }
            var req = (HttpWebRequest)WebRequest.Create(url);
            req.Timeout = 30000;
            req.ReadWriteTimeout = 60000;
            req.UserAgent = "EvilEyeSetup";
            req.AllowAutoRedirect = true;
            if (have > 0) req.AddRange(have);
            using (var resp = (HttpWebResponse)req.GetResponse())
            {
                bool resumed = have > 0 && resp.StatusCode == HttpStatusCode.PartialContent;
                if (!resumed) have = 0;
                long total = size > 0 ? size : (resp.ContentLength > 0 ? resp.ContentLength + have : -1);
                using (var src = resp.GetResponseStream())
                using (var dst = new FileStream(part, resumed ? FileMode.Append : FileMode.Create))
                {
                    var buf = new byte[1 << 16];
                    int n;
                    while ((n = src.Read(buf, 0, buf.Length)) > 0)
                    {
                        cancel.ThrowIfCancellationRequested();
                        dst.Write(buf, 0, n);
                        have += n;
                        if (progress != null) progress(have, total);
                    }
                }
            }
        }
    }

    /// <summary>
    /// Откуда установка берёт тяжёлые файлы: встроенный комплект → кэш → зеркало (/mirror) → интернет.
    /// Остальной код не знает, откуда пришёл файл.
    /// </summary>
    internal sealed class ArtifactSource
    {
        readonly Payload payload;
        readonly string mirror;
        readonly string sourceDirectory;
        readonly Action<string> log;

        public ArtifactSource(Payload payload, string mirror, string sourceDirectory, Action<string> log)
        {
            this.payload = payload;
            this.mirror = mirror;
            this.sourceDirectory = string.IsNullOrWhiteSpace(sourceDirectory) ? payload.SetupDirectory : Path.GetFullPath(sourceDirectory);
            this.log = log;
        }

        /// <summary>Fetch every selected file into the checked SHA-addressed cache before installation mutates program files.</summary>
        public void Preflight(IEnumerable<Artifact> artifacts, Action<long, long> progress, CancellationToken cancel)
        {
            foreach (var artifact in artifacts)
            {
                cancel.ThrowIfCancellationRequested();
                EnsureCached(artifact, progress, cancel);
            }
        }

        /// <summary>Copy a verified cached artifact into a staging directory.</summary>
        public string Get(Artifact a, string destDir, Action<long, long> progress, CancellationToken cancel)
        {
            Directory.CreateDirectory(destDir);
            string dest = Path.Combine(destDir, a.File);
            if(payload.IsFull) {
                Assemble(a,a.FullParts,dest,true,progress,cancel);
                return dest;
            }
            string cached = EnsureCached(a, progress, cancel);
            if (File.Exists(dest) && Downloader.Sha256(dest) == a.Sha256)
            {
                return dest;
            }
            Directory.CreateDirectory(Path.GetDirectoryName(dest));
            File.Copy(cached, dest, true);
            return dest;
        }

        string EnsureCached(Artifact artifact, Action<long, long> progress, CancellationToken cancel)
        {
            string cacheRoot = Path.Combine(Downloader.CacheDir, artifact.Sha256.Substring(0, 2), artifact.Sha256);
            Directory.CreateDirectory(cacheRoot);
            string cached = Path.Combine(cacheRoot, artifact.File);
            if (IsVerified(cached, artifact))
            {
                log("Использую проверенный кэш: " + artifact.File);
                return cached;
            }
            if (File.Exists(cached)) File.Delete(cached);

            if (!string.IsNullOrWhiteSpace(artifact.EmbeddedBundle))
            {
                log("Извлекаю встроенный файл установщика: " + artifact.File);
                payload.ExtractEmbeddedArtifact(artifact, cached, cancel);
                return cached;
            }

            string raw = SafeChild(sourceDirectory, artifact.File);
            if (File.Exists(raw))
            {
                log("Проверяю локальный файл: " + artifact.File);
                CopyVerified(raw, cached, artifact);
                return cached;
            }

            if (payload.IsFull)
            {
                AssembleLocalParts(artifact, cached, cancel);
                return cached;
            }

            // A Lite setup can be pointed at a local Full bundle or reuse a verified
            // part cache. Prefer a complete local set before attempting any network
            // source so the selected offline source has deterministic priority.
            if (HasCompleteLocalMirrorParts(artifact))
            {
                log("Собираю " + artifact.File + " из проверяемых локальных частей");
                Assemble(artifact, artifact.MirrorParts, cached, true, null, cancel);
                return cached;
            }

            try
            {
                if (artifact.Sources.Count > 0)
                {
                    log("Получаю " + artifact.File + " из официального источника");
                    Downloader.Fetch(artifact.Sources, artifact.Sha256, artifact.Size, cached, log, progress, cancel);
                    return cached;
                }
            }
            catch (DownloadFailedException e) { log("Прямые источники недоступны: " + e.Message); }

            AssembleMirrorParts(artifact, cached, progress, cancel);
            return cached;
        }

        void AssembleLocalParts(Artifact artifact, string destination, CancellationToken cancel)
        {
            if (artifact.FullParts.Count == 0)
                throw new DownloadFailedException("В манифесте Full нет частей для " + artifact.File);
            Assemble(artifact, artifact.FullParts, destination, true, null, cancel);
        }

        void AssembleMirrorParts(Artifact artifact, string destination, Action<long, long> progress, CancellationToken cancel)
        {
            if (artifact.MirrorParts.Count == 0)
                throw new DownloadFailedException("Для " + artifact.File + " нет частей в локальном комплекте или релизном зеркале.");
            Assemble(artifact, artifact.MirrorParts, destination, false, progress, cancel);
        }

        bool HasCompleteLocalMirrorParts(Artifact artifact)
        {
            if (artifact.MirrorParts.Count == 0) return false;
            foreach (var part in artifact.MirrorParts)
            {
                string cachedPart = Path.Combine(Downloader.CacheDir, "parts", part.Sha256.Substring(0, 2), part.Sha256, part.File);
                if (IsVerified(cachedPart, part.File, part.Size, part.Sha256)) continue;
                if (FindLocalPart(part.File) == null) return false;
            }
            return true;
        }

        void Assemble(Artifact artifact, IList<ArtifactPart> parts, string destination, bool localOnly,
                      Action<long, long> progress, CancellationToken cancel)
        {
            string temporary = destination + ".assembling";
            try
            {
                long totalBytes = parts.Sum(item => item.Size);
                long doneBytes = 0;
                using (var output = new FileStream(temporary, FileMode.Create, FileAccess.Write, FileShare.None))
                {
                    foreach (var part in parts)
                    {
                        cancel.ThrowIfCancellationRequested();
                        string cachedPart = Path.Combine(Downloader.CacheDir, "parts", part.Sha256.Substring(0, 2), part.Sha256, part.File);
                        if(localOnly && payload.IsFull) {
                            cachedPart=FindLocalPart(part.File);
                            if(cachedPart==null) throw new DownloadFailedException("Нет части "+part.File);
                        }
                        else if (!IsVerified(cachedPart, part.File, part.Size, part.Sha256))
                        {
                            string local = FindLocalPart(part.File);
                            if (local != null) CopyVerified(local, cachedPart, part.File, part.Size, part.Sha256);
                            else if (localOnly) throw new DownloadFailedException("В Full-комплекте отсутствует часть " + part.File);
                            else
                            {
                                var urls = new List<string>();
                                if (!string.IsNullOrEmpty(mirror) && mirror.StartsWith("http", StringComparison.OrdinalIgnoreCase))
                                    urls.Add(mirror.TrimEnd('/') + "/" + Uri.EscapeDataString(part.File));
                                if (!string.IsNullOrWhiteSpace(part.Url) && !urls.Contains(part.Url)) urls.Add(part.Url);
                                if (urls.Count == 0) throw new DownloadFailedException("Нет адреса части " + part.File);
                                Directory.CreateDirectory(Path.GetDirectoryName(cachedPart));
                                int currentIndex = parts.IndexOf(part);
                                long offset = 0;
                                for (int i = 0; i < currentIndex; i++) offset += parts[i].Size;
                                Downloader.Fetch(urls, part.Sha256, part.Size, cachedPart, log,
                                    (done, total) => { if (progress != null) progress(offset + done, totalBytes); }, cancel);
                            }
                        }
                        using (var input = File.OpenRead(cachedPart))
                        {
                            var buffer = new byte[1 << 20];
                            int read;
                            while ((read = input.Read(buffer, 0, buffer.Length)) > 0)
                            {
                                cancel.ThrowIfCancellationRequested();
                                output.Write(buffer, 0, read);
                                doneBytes += read;
                                if (progress != null) progress(doneBytes, totalBytes);
                            }
                        }
                    }
                    output.Flush(true);
                }
                if (!IsVerified(temporary, artifact))
                    throw new DownloadFailedException(artifact.File + ": собранные части не совпадают с SHA-256 манифеста.");
                if (File.Exists(destination)) File.Delete(destination);
                File.Move(temporary, destination);
            }
            catch
            {
                try { if (File.Exists(temporary)) File.Delete(temporary); } catch (IOException) { }
                throw;
            }
        }

        string FindLocalPart(string file)
        {
            string candidate = SafeChild(sourceDirectory, file);
            if (File.Exists(candidate)) return candidate;
            candidate = SafeChild(sourceDirectory, Path.Combine("parts", file));
            if (File.Exists(candidate)) return candidate;
            if (!string.IsNullOrWhiteSpace(mirror) && !mirror.StartsWith("http", StringComparison.OrdinalIgnoreCase))
            {
                candidate = SafeChild(Path.GetFullPath(mirror), file);
                if (File.Exists(candidate)) return candidate;
                candidate = SafeChild(Path.GetFullPath(mirror), Path.Combine("parts", file));
                if (File.Exists(candidate)) return candidate;
            }
            return null;
        }

        static string SafeChild(string root, string relative)
        {
            ArtifactPart.ValidateRelative(relative);
            string fullRoot = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
            string fullPath = Path.GetFullPath(Path.Combine(root, relative));
            if (!fullPath.StartsWith(fullRoot, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("Путь артефакта выходит из выбранного каталога: " + relative);
            return fullPath;
        }

        static bool IsVerified(string path, Artifact artifact)
        {
            return IsVerified(path, artifact.File, artifact.Size, artifact.Sha256);
        }

        static bool IsVerified(string path, string file, long size, string digest)
        {
            if (!File.Exists(path)) return false;
            var info = new FileInfo(path);
            return info.Length == size && string.Equals(Downloader.Sha256(path), digest, StringComparison.OrdinalIgnoreCase);
        }

        static void CopyVerified(string source, string destination, Artifact artifact)
        {
            CopyVerified(source, destination, artifact.File, artifact.Size, artifact.Sha256);
        }

        static void CopyVerified(string source, string destination, string file, long size, string digest)
        {
            var info = new FileInfo(source);
            if (info.Length != size || !string.Equals(Downloader.Sha256(source), digest, StringComparison.OrdinalIgnoreCase))
                throw new DownloadFailedException(file + ": локальный файл или часть не совпадает с манифестом.");
            Directory.CreateDirectory(Path.GetDirectoryName(destination));
            string temporary = destination + ".copying";
            File.Copy(source, temporary, true);
            if (File.Exists(destination)) File.Delete(destination);
            File.Move(temporary, destination);
        }
    }
}
