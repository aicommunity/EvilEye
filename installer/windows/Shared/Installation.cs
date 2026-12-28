using System;
using System.IO;
using System.Net;
using System.Diagnostics;
using System.Management;
using System.Threading;
using System.Windows.Forms;
using System.Web.Script.Serialization;

namespace EvilEye.Setup
{
internal sealed class Installation
{
    public string Product = "EvilEye";
    public string Id = null, Site = null, Runtime = null, Version = null, Profile = null;
    public bool Automatic = false;
    public string Python
    {
        get {
            return Path.Combine(Runtime, "python.exe");
        }
    }
    public string TaskName
    {
        get {
            return "EvilEye-" + Id;
        }
    }
    public static string Pointer(string root)
    {
        return Path.Combine(root, "active.json");
    }
    public static Installation Read(string root, string name = "active.json")
    {
        string file = Path.Combine(root, name);
        if (!File.Exists(file))
            return null;
        var raw = File.ReadAllText(file);
        var app = new JavaScriptSerializer().Deserialize<Installation>(raw);
        Guid g;
        if (Json.Str(Json.Parse(raw), "Product") != "EvilEye" || !Guid.TryParseExact(app.Id, "N", out g) ||
            !Guid.TryParseExact(Path.GetFileName(app.Runtime), "N", out g) ||
            !String.Equals(Path.GetDirectoryName(Path.GetFullPath(app.Runtime)), Path.Combine(root, "versions"),
                           StringComparison.OrdinalIgnoreCase) ||
            File.ReadAllText(Path.Combine(app.Runtime, ".owner")) != app.Id)
            throw new InvalidDataException("Не подтверждена принадлежность установки EvilEye.");
        return app;
    }
    public void Activate(string root)
    {
        var next = Path.Combine(root, Guid.NewGuid().ToString("N") + ".tmp");
        File.WriteAllText(next, new JavaScriptSerializer().Serialize(this));
        string dest = Pointer(root);
        if (File.Exists(dest))
            File.Replace(next, dest, Path.Combine(root, "previous.json"));
        else
            File.Move(next, dest);
    }
    public const string Url = "http://127.0.0.1:8181";
    public bool Ready()
    {
        try
        {
            var req = (HttpWebRequest)WebRequest.Create(Url + "/ready");
            req.Proxy = null;
            req.Timeout = 1000;
            req.AllowAutoRedirect = false;
            using (var response = req.GetResponse()) using (
                var reader = new StreamReader(
                    response.GetResponseStream())) return Json.Str(Json.Parse(reader.ReadToEnd()), "status") == "ok";
        }
        catch (WebException)
        {
            return false;
        }
    }
    public int Owner()
    {
        using (var query = new ManagementObjectSearcher(
                   @"root\StandardCimv2", "SELECT OwningProcess FROM MSFT_NetTCPConnection WHERE LocalPort=8181 AND " +
                                          "State=2")) using (var items =
                                                                 query.Get()) foreach (ManagementObject item in items)
        {
            int pid = Convert.ToInt32(item["OwningProcess"]);
            using (var proc = Process.GetProcessById(pid)) if (
                !String.Equals(
                    proc.MainModule.FileName, Python,
                    StringComparison
                        .OrdinalIgnoreCase)) throw new InvalidOperationException("Порт 8181 занят другим приложением.");
            return pid;
        }
        return 0;
    }
    public void RequestStop()
    {
        int pid = Owner();
        if (pid == 0)
            return;
        using (var own = Process.GetProcessById(pid))
        {
            if (!String.Equals(own.MainModule.FileName, Python, StringComparison.OrdinalIgnoreCase))
                throw new IOException("Сервер изменился.");
            File.WriteAllText(Path.Combine(Site, ".stop-" + pid), "stop");
            if (!own.WaitForExit(60000))
                throw new TimeoutException("Сервер ещё работает. Остановите его перед продолжением.");
        }
    }
    public void Start(bool browse)
    {
        Process child = null;
        if (Owner() == 0)
        {
            var psi = new ProcessStartInfo(Python,
                                           Proc.Join(new[] { "-I", "-X", "utf8", Path.Combine(Runtime, "start.py"),
                                                             "--host", "127.0.0.1", "--port", "8181", "--no-reload" }));
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.WorkingDirectory = Site;
            Proc.CleanPythonEnv(psi.Environment, Python);
            psi.Environment["EVILEYE_SITE_DIR"] = Site;
            psi.Environment["EVILEYE_DATA_DIR"] = Path.Combine(Site, "EvilEyeData");
            psi.Environment["YOLO_CONFIG_DIR"] = Path.Combine(Site, ".cache", "yolo");
            psi.Environment["MPLCONFIGDIR"] = Path.Combine(Site, ".cache", "mpl");
            psi.Environment["TORCH_HOME"] = Path.Combine(Site, ".cache", "torch");
            psi.Environment["RF_HOME"] = Path.Combine(Site, "models");
            psi.Environment["YOLO_AUTOINSTALL"] = "false";
            psi.Environment["YOLO_OFFLINE"] = "true";
            psi.Environment["NO_ALBUMENTATIONS_UPDATE"] = "1";
            child = Process.Start(psi);
        }
        try
        {
            for (int i = 0; i < 180; i++)
            {
                if (child != null && child.HasExited)
                    break;
                if (Owner() != 0 && Ready())
                {
                    var req = (HttpWebRequest)WebRequest.Create(Url + "/");
                    req.Timeout = 5000;
                    req.Proxy = null;
                    req.AllowAutoRedirect = false;
                    using (var response = req.GetResponse())
                    {
                    }
                    if (browse)
                        Process.Start(new ProcessStartInfo(Url) { UseShellExecute = true });
                    return;
                }
                Thread.Sleep(500);
            }
            throw new Exception("Сервер не запустился. Проверьте журналы в " + Site);
        }
        catch
        {
            if (child != null && !child.HasExited)
                child.Kill();
            throw;
        }
    }
}
}
