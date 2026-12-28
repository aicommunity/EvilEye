using System;
using System.IO;
using System.IO.Compression;
using System.Text;

namespace EvilEye.Setup
{
    /// <summary>
    /// Распаковка .tar.gz (переносимый Python поставляется так). В .NET Framework нет tar, поэтому
    /// здесь минимальная реализация: обычные файлы и папки, длинные имена GNU («L») и PAX («x»).
    /// Ссылки пропускаются. stripPrefix убирает верхнюю папку архива («python/»).
    /// </summary>
    internal static class TarGz
    {
        public static int Extract(string archive, string destDir, string stripPrefix, Action<long, long> progress = null)
        {
            string root = Path.GetFullPath(destDir).TrimEnd('\\') + "\\";
            int files = 0;
            using (var fs = File.OpenRead(archive))
            using (var gz = new GZipStream(fs, CompressionMode.Decompress))
            {
                var header = new byte[512];
                string longName = null;
                while (true)
                {
                    if (!ReadFull(gz, header, 512)) break;
                    if (IsZero(header)) break;
                    string name = Str(header, 0, 100);
                    string prefix = Str(header, 345, 155);
                    if (prefix.Length > 0) name = prefix + "/" + name;
                    long size = Octal(header, 124, 12);
                    char type = (char)header[156];
                    long padded = (size + 511) / 512 * 512;

                    if (type == 'L' || type == 'x' || type == 'g')
                    {
                        byte[] data = new byte[padded];
                        if (!ReadFull(gz, data, (int)padded)) throw new EndOfStreamException("Архив оборван");
                        string text = Encoding.UTF8.GetString(data, 0, (int)size);
                        if (type == 'L') longName = text.TrimEnd('\0');
                        else if (type == 'x') longName = PaxPath(text) ?? longName;
                        continue;
                    }
                    if (longName != null) { name = longName; longName = null; }

                    string rel = name.Replace('\\', '/');
                    if (!string.IsNullOrEmpty(stripPrefix))
                    {
                        if (rel.StartsWith(stripPrefix, StringComparison.Ordinal)) rel = rel.Substring(stripPrefix.Length);
                        else if (rel.TrimEnd('/') + "/" == stripPrefix) rel = "";
                    }
                    string target = rel.Length == 0 ? root : Path.GetFullPath(Path.Combine(root, rel.Replace('/', '\\')));
                    if (!target.StartsWith(root, StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException("Недопустимый путь в архиве: " + name);

                    if (type == '5')
                    {
                        Directory.CreateDirectory(target);
                        Skip(gz, padded);
                    }
                    else if (type == '0' || type == '\0' || type == '7')
                    {
                        Directory.CreateDirectory(Path.GetDirectoryName(target));
                        using (var outFile = File.Create(target))
                            Copy(gz, outFile, size);
                        Skip(gz, padded - size);
                        files++;
                        if (progress != null) progress(fs.Position, fs.Length);
                    }
                    else
                    {
                        Skip(gz, padded);       // ссылки и прочее не нужны
                    }
                }
            }
            return files;
        }

        static string PaxPath(string text)
        {
            // записи вида "<длина> path=<значение>\n"
            foreach (string line in text.Split('\n'))
            {
                int sp = line.IndexOf(' ');
                if (sp < 0) continue;
                string kv = line.Substring(sp + 1);
                if (kv.StartsWith("path=", StringComparison.Ordinal)) return kv.Substring(5);
            }
            return null;
        }

        static bool ReadFull(Stream s, byte[] buf, int count)
        {
            int off = 0;
            while (off < count)
            {
                int n = s.Read(buf, off, count - off);
                if (n <= 0) return off == 0 ? false : throw new EndOfStreamException("Архив оборван");
                off += n;
            }
            return true;
        }

        static void Copy(Stream src, Stream dst, long count)
        {
            var buf = new byte[1 << 16];
            while (count > 0)
            {
                int n = src.Read(buf, 0, (int)Math.Min(buf.Length, count));
                if (n <= 0) throw new EndOfStreamException("Архив оборван");
                dst.Write(buf, 0, n);
                count -= n;
            }
        }

        static void Skip(Stream s, long count)
        {
            var buf = new byte[8192];
            while (count > 0)
            {
                int n = s.Read(buf, 0, (int)Math.Min(buf.Length, count));
                if (n <= 0) throw new EndOfStreamException("Архив оборван");
                count -= n;
            }
        }

        static bool IsZero(byte[] b)
        {
            foreach (byte x in b) if (x != 0) return false;
            return true;
        }

        static string Str(byte[] b, int off, int len)
        {
            int end = off;
            while (end < off + len && b[end] != 0) end++;
            return Encoding.UTF8.GetString(b, off, end - off);
        }

        static long Octal(byte[] b, int off, int len)
        {
            if ((b[off] & 0x80) != 0)
            {
                // двоичная запись больших размеров (GNU)
                long v = 0;
                for (int i = off + 1; i < off + len; i++) v = (v << 8) | b[i];
                return v;
            }
            string s = Str(b, off, len).Trim(' ', '\0');
            return s.Length == 0 ? 0 : Convert.ToInt64(s, 8);
        }
    }
}
