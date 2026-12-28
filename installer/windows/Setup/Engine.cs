using System;
using System.IO;
using System.Diagnostics;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Text;
using System.Web.Script.Serialization;
using System.Security.Principal;
using Microsoft.Win32;

namespace EvilEye.Setup
{
internal sealed class Engine
{
    internal readonly Payload P = new Payload();
    internal string Root, Site, Profile = "cpu", Mode = "json", DbHost = "127.0.0.1", DbName = "evil_eye_db",
                                DbUser = "evileye", Password = "";
    internal int Port = 5432;
    internal bool Auto;
    internal Action<string> Log;
    internal readonly CancellationTokenSource Cancel = new CancellationTokenSource();
    internal List<Artifact> Files
    {
        get {
            return P.ArtifactsFor(Profile).Where(x => x.Kind != "postgres" || Mode == "local").ToList();
        }
    }
    internal long Size
    {
        get {
            return Files.Sum(a => a.Size);
        }
    }
    internal void Fetch(string work)
    {
        var source = new ArtifactSource(P, null, null, Log);
        var files = Files;
        if (P.IsFull)
            foreach (var a in files)
                foreach (var part in a.FullParts)
                {
                    var file = Path.Combine(P.SetupDirectory, part.File);
                    if (!File.Exists(file) || Downloader.Sha256(file) != part.Sha256)
                        throw new InvalidDataException("Проверьте часть " + part.File);
                }
        foreach (var a in files)
        {
            string folder = a.Kind == "wheel"   ? "wheels"
                            : a.Kind == "video" ? "videos"
                            : a.Kind == "model" ? "models"
                                                : "";
            source.Get(a, Path.Combine(work, folder), null, Cancel.Token);
        }
    }
    void Run(string exe, string cwd, params string[] args)
    {
        int rc = Proc.Run(exe, args, cwd, Log, cancellation: Cancel.Token);
        if (rc != 0)
            throw new Exception(Path.GetFileName(exe) + " завершился с кодом " + rc);
    }
    void Configure(Installation app, string work)
    {
        var args = new[] { "-I", "-X", "utf8", Path.Combine(work, "site.py"), Site, work };
        P.ExtractResource("site.py", args[3]);
        var psi = new ProcessStartInfo(app.Python, Proc.Join(args)) { UseShellExecute = false,
                                                                      CreateNoWindow = true,
                                                                      RedirectStandardInput = true,
                                                                      RedirectStandardError = true,
                                                                      RedirectStandardOutput = true,
                                                                      WorkingDirectory = work,
                                                                      StandardErrorEncoding = Encoding.UTF8,
                                                                      StandardOutputEncoding = Encoding.UTF8 };
        Proc.CleanPythonEnv(psi.Environment, app.Python);
        psi.Environment["EVILEYE_SITE_DIR"] = Site;
        psi.Environment["NO_ALBUMENTATIONS_UPDATE"] = "1";
        psi.Environment["YOLO_CONFIG_DIR"] = Path.Combine(work, "yolo");
        psi.Environment["MPLCONFIGDIR"] = Path.Combine(work, "mpl");
        using (var child = Process.Start(psi))
        {
            var stdout = child.StandardOutput.ReadToEndAsync();
            var stderr = child.StandardError.ReadToEndAsync();
            var data = new { upgrade = File.Exists(Installation.Pointer(Root)), profile = Profile, mode = Mode,
                             database = new { host_name = DbHost, port = Port, database_name = DbName,
                                              user_name = DbUser, password = Password } };
            var input = Encoding.UTF8.GetBytes(new JavaScriptSerializer().Serialize(data));
            child.StandardInput.BaseStream.Write(input, 0, input.Length);
            child.StandardInput.Close();
            if (!child.WaitForExit(600000))
            {
                Proc.KillTree(child);
                throw new TimeoutException();
            }
            if (child.ExitCode != 0)
            {
                var error = stderr.Result;
                if (Password.Length > 0)
                    error = error.Replace(Password, "***");
                throw new Exception(error);
            }
            Log(stdout.Result);
        }
    }
    static string Shortcut(string id)
    {
        return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs),
                            "EvilEye " + id.Substring(0, 8) + ".lnk");
    }
    void Register(Installation app, bool remove)
    {
        string exe = Path.Combine(Root, "EvilEye.exe");
        string link = Shortcut(app.Id);
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        dynamic sc = shell.CreateShortcut(link);
        if (File.Exists(link) && !String.Equals((string)sc.TargetPath, exe, StringComparison.OrdinalIgnoreCase))
            throw new IOException("Ярлык принадлежит другой программе.");
        if (remove)
            File.Delete(link);
        else
        {
            sc.TargetPath = exe;
            sc.WorkingDirectory = Site;
            sc.Save();
        }
        string key = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\EvilEye-" + app.Id;
        if (remove)
            Registry.CurrentUser.DeleteSubKeyTree(key, false);
        else
            using (var reg = Registry.CurrentUser.CreateSubKey(key))
            {
                reg.SetValue("DisplayName", "EvilEye");
                reg.SetValue("DisplayVersion", app.Version);
                reg.SetValue("InstallLocation", Root);
                reg.SetValue("UninstallString", Proc.Quote(Path.Combine(Root, "Maintenance.exe")) + " /remove");
            }
    }
    internal void Schedule(Installation app, bool enable)
    {
        dynamic service = Activator.CreateInstance(Type.GetTypeFromProgID("Schedule.Service"));
        service.Connect();
        dynamic folder = service.GetFolder(@"\");
        dynamic old = null;
        try
        {
            old = folder.GetTask(app.TaskName);
        }
        catch (FileNotFoundException)
        {
        }
        string exe = Path.Combine(Root, "EvilEye.exe");
        if (old != null)
        {
            if (old.Definition.RegistrationInfo.Description != "EvilEye " + app.Id ||
                !String.Equals((string)old.Definition.Actions[1].Path, exe, StringComparison.OrdinalIgnoreCase))
                throw new Exception("Задача не принадлежит этой установке.");
            if (!enable)
                folder.DeleteTask(app.TaskName, 0);
            return;
        }
        if (!enable)
            return;
        dynamic def = service.NewTask(0);
        def.RegistrationInfo.Description = "EvilEye " + app.Id;
        def.Settings.ExecutionTimeLimit = "PT0S";
        def.Settings.DisallowStartIfOnBatteries = false;
        def.Settings.StartWhenAvailable = true;
        def.Triggers.Create(8);
        dynamic action = def.Actions.Create(0);
        action.Path = exe;
        action.Arguments = "--boot";
        action.WorkingDirectory = Root;
        // S4U, least privilege, same local identity, no password in task XML.
        string user = WindowsIdentity.GetCurrent().Name;
        def.Principal.UserId = user;
        def.Principal.LogonType = 2;
        def.Principal.RunLevel = 0;
        folder.RegisterTaskDefinition(app.TaskName, def, 2, user, null, 2);
    }
    void Switch(Installation old, Installation next)
    {
        bool running = old != null && old.Owner() != 0;
        string history = Path.Combine(Root, "previous.json");
        var previous = File.Exists(history) ? File.ReadAllBytes(history) : null;
        if (running)
            old.RequestStop();
        bool changed = false;
        try
        {
            if (next.Automatic || (old != null && old.Automatic))
                Schedule(next, next.Automatic);
            next.Activate(Root);
            changed = true;
            Register(next, false);
            next.Start(false);
        }
        catch
        {
            if (changed)
            {
                if (old != null)
                {
                    old.Activate(Root);
                    if (previous == null)
                        File.Delete(history);
                    else
                        File.WriteAllBytes(history, previous);
                    Register(old, false);
                }
                else
                {
                    File.Delete(Installation.Pointer(Root));
                    Register(next, true);
                }
            }
            if (next.Automatic || (old != null && old.Automatic))
                Schedule(next, old != null && old.Automatic);
            if (running)
                old.Start(false);
            throw;
        }
    }
    internal void Install()
    {
        Root = Path.GetFullPath(Root).TrimEnd('\\');
        Site = Path.GetFullPath(Site).TrimEnd('\\');
        if ((Site + "\\").StartsWith(Root + "\\", StringComparison.OrdinalIgnoreCase) ||
            (Root + "\\").StartsWith(Site + "\\", StringComparison.OrdinalIgnoreCase))
            throw new IOException("Каталоги данных и приложения должны быть раздельными.");
        var old = Installation.Read(Root);
        if (old == null && Directory.Exists(Root) && Directory.EnumerateFileSystemEntries(Root).Any())
            throw new IOException("Выберите пустой каталог программы.");
        if (old != null)
            Site = old.Site;
        else if (Directory.Exists(Site) && !File.Exists(Path.Combine(Site, ".evileye-managed")) &&
                 Directory.EnumerateFileSystemEntries(Site).Any())
            throw new IOException("Выберите пустой каталог сайта.");
        if (!Auto && old != null && old.Automatic &&
            !new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator))
            throw new UnauthorizedAccessException("Отключение автозапуска требует прав администратора.");
        if ((Mode == "local" || Auto) &&
            !new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator))
            throw new UnauthorizedAccessException("Для службы нужны права администратора.");
        if (new DriveInfo(Path.GetPathRoot(Root)).AvailableFreeSpace < Size * 3)
            throw new IOException("Мало места для распаковки и установки.");
        Directory.CreateDirectory(Root);
        var next = new Installation { Id = old == null ? Guid.NewGuid().ToString("N") : old.Id,
                                      Runtime = Path.Combine(Root, "versions", Guid.NewGuid().ToString("N")),
                                      Site = Site,
                                      Version = P.Version,
                                      Profile = Profile,
                                      Automatic = Auto };
        var work = Path.Combine(Path.GetTempPath(), "EvilEye-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(work);
        bool installed = false;
        try
        {
            Fetch(work);
            Cancel.Token.ThrowIfCancellationRequested();
            Directory.CreateDirectory(next.Runtime);
            File.WriteAllText(Path.Combine(next.Runtime, ".owner"), next.Id);
            using (var vc = Registry.LocalMachine.OpenSubKey(@"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64"))
            {
                if (vc == null || Convert.ToInt32(vc.GetValue("Installed", 0)) != 1 ||
                    Convert.ToInt32(vc.GetValue("Minor", 0)) < 44)
                {
                    var psi =
                        new ProcessStartInfo(Path.Combine(work, "vc_redist.x64.exe"),
                                             "/install /passive /norestart") { UseShellExecute = true, Verb = "runas" };
                    using (var vcSetup = Process.Start(psi))
                    {
                        vcSetup.WaitForExit();
                        if (vcSetup.ExitCode == 3010)
                            throw new Exception(
                                "Перезагрузите Windows для завершения установки VC++ и повторите установку.");
                        if (vcSetup.ExitCode != 0 && vcSetup.ExitCode != 1638)
                            throw new Exception("Ошибка VC++: " + vcSetup.ExitCode);
                    }
                }
            }
            Log("Распаковка Python");
            TarGz.Extract(Path.Combine(work, "python.tgz"), next.Runtime, "python/");
            string wheels = Path.Combine(work, "wheels");
            File.WriteAllLines(Path.Combine(work, "packages.txt"),
                               Directory.GetFiles(wheels, "*.whl").Select(f => "./wheels/" + Path.GetFileName(f)));
            Run(next.Python, work, "-Im", "pip", "install", "--no-index", "--no-compile", "--no-deps", "-r",
                "packages.txt");
            Run(next.Python, work, "-Im", "pip", "check");
            P.ExtractResource("start.py", Path.Combine(next.Runtime, "start.py"));
            Configure(next, work);
            Cancel.Token.ThrowIfCancellationRequested();
            P.ExtractResource("launcher.exe", Path.Combine(Root, "EvilEye.exe"));
            if (!String.Equals(System.Windows.Forms.Application.ExecutablePath, Path.Combine(Root, "Maintenance.exe"),
                               StringComparison.OrdinalIgnoreCase))
                File.Copy(System.Windows.Forms.Application.ExecutablePath, Path.Combine(Root, "Maintenance.exe"), true);
            Switch(old, next);
            installed = true;
            Log("Первый вход admin: " + Path.Combine(Site, "web_admin_bootstrap_password.txt"));
        }
        finally
        {
            if (!installed && Directory.Exists(next.Runtime))
            {
                var current = Installation.Read(Root);
                if (current == null || current.Runtime != next.Runtime)
                    Directory.Delete(next.Runtime, true);
                if (current == null && old == null)
                {
                    File.Delete(Path.Combine(Root, "EvilEye.exe"));
                    File.Delete(Path.Combine(Root, "Maintenance.exe"));
                    string versions = Path.Combine(Root, "versions");
                    if (!Directory.EnumerateFileSystemEntries(versions).Any())
                        Directory.Delete(versions);
                }
            }
            Directory.Delete(work, true);
        }
    }
    internal void Rollback()
    {
        var old = Installation.Read(Root);
        var next = Installation.Read(Root, "previous.json");
        if (next == null || old == null || next.Id != old.Id)
            throw new IOException("Нет предыдущей версии.");
        Site = old.Site;
        Switch(old, next);
    }
    internal void Remove()
    {
        var app = Installation.Read(Root);
        if (app == null)
            throw new IOException("Нет активной установки.");
        app.RequestStop();
        if (app.Automatic)
            Schedule(app, false);
        Register(app, true);
        foreach (string dir in Directory.GetDirectories(Path.Combine(Root, "versions")))
        {
            Guid id;
            if (Guid.TryParseExact(Path.GetFileName(dir), "N", out id) && File.Exists(Path.Combine(dir, ".owner")) &&
                File.ReadAllText(Path.Combine(dir, ".owner")) == app.Id &&
                (File.GetAttributes(dir) & FileAttributes.ReparsePoint) == 0)
                Directory.Delete(dir, true);
        }
        foreach (var name in new[] { "active.json", "previous.json", "EvilEye.exe" })
            File.Delete(Path.Combine(Root, name));
        string maintenance = Path.Combine(Root, "Maintenance.exe");
        if (!String.Equals(maintenance, System.Windows.Forms.Application.ExecutablePath,
                           StringComparison.OrdinalIgnoreCase))
            File.Delete(maintenance);
        else
        {
            // A running image cannot be deleted. Move only this verified
            // uninstaller out of the installation directory for the next install.
            string temp = Path.Combine(Path.GetTempPath(), "EvilEye-uninstall-" + app.Id + ".exe");
            try
            {
                File.Move(maintenance, temp);
                Log("После завершения удалите временный файл " + temp);
            }
            catch (IOException)
            {
                Log("После завершения удалите " + maintenance);
            }
        }
        if (!Directory.EnumerateFileSystemEntries(Path.Combine(Root, "versions")).Any())
            Directory.Delete(Path.Combine(Root, "versions"));
        Log("Данные и PostgreSQL сохранены. Каталог: " + app.Site);
    }
}
}
