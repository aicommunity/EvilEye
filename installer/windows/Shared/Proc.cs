using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;

namespace EvilEye.Setup
{
    /// <summary>Запуск процессов (Python, pip) с очищенным окружением и записью вывода в журнал.</summary>
    internal static class Proc
    {
        /// <summary>Переменные, которые ломают чужой Python (например, PYTHONHOME от другой версии).</summary>
        public static readonly string[] PythonVars =
        {
            "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONUSERBASE", "PYTHONEXECUTABLE",
            "PYTHONSAFEPATH", "PYTHONNOUSERSITE", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__", "CONDA_PREFIX",
            "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_FIND_LINKS", "PIP_NO_INDEX", "PIP_CONFIG_FILE",
            "PIP_TRUSTED_HOST", "PIP_CERT", "PIP_CLIENT_CERT",
        };

        public static string Quote(string arg)
        {
            if (arg.Length > 0 && arg.IndexOfAny(new[] { ' ', '\t', '"' }) < 0) return arg;
            var sb = new StringBuilder("\"");
            int slashes = 0;
            foreach (char c in arg)
            {
                if (c == '\\') { slashes++; continue; }
                if (c == '"') { sb.Append('\\', slashes * 2 + 1).Append('"'); slashes = 0; continue; }
                sb.Append('\\', slashes).Append(c);
                slashes = 0;
            }
            sb.Append('\\', slashes * 2).Append('"');
            return sb.ToString();
        }

        public static string Join(IEnumerable<string> args)
        {
            var parts = new List<string>();
            foreach (var a in args) parts.Add(Quote(a));
            return string.Join(" ", parts);
        }

        /// <summary>Убрать переменные PYTHON* и поставить папки Python первыми в PATH.</summary>
        public static void CleanPythonEnv(IDictionary<string, string> env, string pythonExe)
        {
            foreach (var v in PythonVars) env.Remove(v);
            if (string.IsNullOrEmpty(pythonExe)) return;
            string dir = Path.GetDirectoryName(pythonExe);
            var dirs = new List<string> { dir };
            string scripts = Path.Combine(dir, "Scripts");
            if (Directory.Exists(scripts)) dirs.Add(scripts);
            string path;
            env.TryGetValue("PATH", out path);
            env["PATH"] = string.Join(";", dirs) + ";" + (path ?? "");
            env["PYTHONIOENCODING"] = "utf-8";
            env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1";
            env["PIP_NO_INPUT"] = "1";
        }

        /// <summary>Запустить и дождаться. Вывод построчно уходит в log. Возвращает код выхода.</summary>
        public static int Run(string exe, IEnumerable<string> args, string cwd, Action<string> log,
                              int timeoutMs = 30 * 60 * 1000, string pythonForEnv = null,
                              IDictionary<string, string> extraEnvironment = null,
                              CancellationToken cancellation = default(CancellationToken))
        {
            var psi = new ProcessStartInfo(exe, Join(args))
            {
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
                WorkingDirectory = cwd ?? Environment.CurrentDirectory,
            };
            CleanPythonEnv(psi.Environment, pythonForEnv ?? exe);
            if (extraEnvironment != null)
                foreach (var item in extraEnvironment) psi.Environment[item.Key] = item.Value;
            if (log != null) log("> " + exe + " " + psi.Arguments);
            using (var p = new Process { StartInfo = psi })
            {
                p.OutputDataReceived += (s, e) => { if (e.Data != null && log != null) log(e.Data); };
                p.ErrorDataReceived += (s, e) => { if (e.Data != null && log != null) log(e.Data); };
                p.Start();
                p.BeginOutputReadLine();
                p.BeginErrorReadLine();
                var timer = Stopwatch.StartNew();
                try
                {
                    while (!p.WaitForExit(250))
                    {
                        cancellation.ThrowIfCancellationRequested();
                        if (timer.ElapsedMilliseconds < timeoutMs) continue;
                        KillTree(p);
                        if (log != null) log("Процесс не ответил за отведённое время и остановлен.");
                        return -1;
                    }
                    p.WaitForExit();
                    return p.ExitCode;
                }
                catch (OperationCanceledException)
                {
                    KillTree(p);
                    if (log != null) log("Процесс и его дочерние процессы остановлены по отмене.");
                    throw;
                }
            }
        }

        /// <summary>Запустить и вернуть stdout целиком (для проверки Python).</summary>
        public static string Capture(string exe, IEnumerable<string> args, int timeoutMs, out int exitCode)
        {
            var psi = new ProcessStartInfo(exe, Join(args))
            {
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
            };
            CleanPythonEnv(psi.Environment, exe);
            exitCode = -1;
            try
            {
                using (var p = Process.Start(psi))
                {
                    var err = p.StandardError.ReadToEndAsync();
                    var output = p.StandardOutput.ReadToEndAsync();
                    if (!p.WaitForExit(timeoutMs))
                    {
                        KillTree(p);
                        return null;
                    }
                    p.WaitForExit();
                    exitCode = p.ExitCode;
                    return output.Result;
                }
            }
            catch (Exception)
            {
                return null;
            }
        }

        public static void KillTree(Process process)
        {
            if (process == null) return;
            try
            {
                if (process.HasExited) return;
                using (var kill = Process.Start(new ProcessStartInfo("taskkill.exe", "/PID " + process.Id + " /T /F")
                    { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true }))
                {
                    if (kill != null && !kill.WaitForExit(5000)) { try { kill.Kill(); } catch { } }
                }
            }
            catch (Exception) { try { if (!process.HasExited) process.Kill(); } catch (Exception) { } }
        }
    }
}
