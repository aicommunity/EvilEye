using System;
using System.IO;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using System.Drawing;
using System.Security.Principal;
using System.Diagnostics;
namespace EvilEye.Setup
{
internal class WizardForm : Form
{
    readonly Engine engine;
    readonly TableLayoutPanel panel =
        new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, AutoScroll = true, Padding = new Padding(18) };
    readonly ComboBox profile = Choice("CPU", "NVIDIA CUDA");
    readonly ComboBox db = Choice("Журналы JSON", "Существующий PostgreSQL", "Установить PostgreSQL");
    readonly ComboBox action =
        Choice("Установить / обновить / восстановить", "Вернуть предыдущую версию", "Удалить программу");
    readonly CheckBox auto = new CheckBox { Text = "При загрузке Windows", AutoSize = true };
    readonly TextBox root = new TextBox(), site = new TextBox(), host = new TextBox { Text = "127.0.0.1" },
                     user = new TextBox { Text = "evileye" }, password = new TextBox { UseSystemPasswordChar = true },
                     port = new TextBox { Text = "5432" }, database = new TextBox { Text = "evil_eye_db" };
    readonly TextBox output =
        new TextBox { Multiline = true, ReadOnly = true, Height = 106, ScrollBars = ScrollBars.Vertical };
    readonly Label size = new Label { AutoSize = true };
    readonly Button go = new Button { Text = "Продолжить", AutoSize = true };
    readonly Button cancel = new Button { Text = "Отмена", AutoSize = true };
    bool running;
    static ComboBox Choice(params string[] labels)
    {
        var c = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList };
        c.Items.AddRange(labels);
        c.SelectedIndex = 0;
        return c;
    }
    void Row(string caption, Control value)
    {
        panel.Controls.Add(new Label { Text = caption, AutoSize = true, Margin = new Padding(3, 7, 10, 3) });
        value.Dock = DockStyle.Top;
        panel.Controls.Add(value);
    }
    void Log(string text)
    {
        if (InvokeRequired)
        {
            BeginInvoke(new Action<string>(Log), text);
            return;
        }
        output.AppendText(text + Environment.NewLine);
    }
    void RefreshOptions()
    {
        engine.Profile = profile.SelectedIndex == 1 ? "cuda" : "cpu";
        engine.Mode = new[] { "json", "external", "local" }[db.SelectedIndex];
        host.Enabled = user.Enabled = password.Enabled = database.Enabled = db.SelectedIndex == 1;
        port.Enabled = db.SelectedIndex != 0;
        size.Text = String.Format("{0} до {1:N1} ГиБ. Резерв от {2:N1} ГиБ", engine.P.IsFull ? "Комплект" : "Загрузка",
                                  engine.Size / 1073741824d, 3 * engine.Size / 1073741824d);
    }
    public WizardForm(Engine e, bool remove)
    {
        engine = e;
        engine.Log = Log;
        Text = "EvilEye  " + e.P.Version + "  ·  " + e.P.DistributionType.ToUpperInvariant();
        Font = new Font("Segoe UI", 10);
        AutoScaleMode = AutoScaleMode.Dpi;
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(780, Math.Min(760, Screen.PrimaryScreen.WorkingArea.Height - 80));
        panel.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        panel.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        Controls.Add(panel);
        root.Text = e.Root;
        site.Text = e.Site;
        Row("Действие", action);
        Row("Каталог программы", root);
        Row("Настройки и данные", site);
        Row("Вычисления", profile);
        Row("Автозапуск", auto);
        Row("Хранилище", db);
        Row("Сервер", host);
        Row("Порт", port);
        Row("База данных", database);
        Row("Пользователь", user);
        Row("Пароль", password);
        Row("Место на диске", size);
        Row("Диагностика", output);
        var buttons = new FlowLayoutPanel { AutoSize = true };
        buttons.Controls.Add(go);
        buttons.Controls.Add(cancel);
        Row("", buttons);
        profile.SelectedIndexChanged += (s, a) => RefreshOptions();
        db.SelectedIndexChanged += (s, a) => RefreshOptions();
        if (remove)
            action.SelectedIndex = 2;
        Shown += async (s, a) =>
        {
            go.Enabled = false;
            try
            {
                var existing = Installation.Read(root.Text);
                var gpu = await Task.Run(() => GpuProbe.RunIsolated(Log));
                profile.SelectedIndex =
                    (existing != null ? existing.Profile : Json.Str(gpu, "recommended_profile")) == "cuda" ? 1 : 0;
                if (existing != null)
                {
                    auto.Checked = existing.Automatic;
                    site.Text = existing.Site;
                    db.Enabled = site.Enabled = root.Enabled = false;
                    Log("Настройки существующего сайта сохраняются.");
                }
            }
            catch (Exception ex)
            {
                Log(ex.Message);
            }
            RefreshOptions();
            go.Enabled = true;
        };
        go.Click += Execute;
        cancel.Click += (s, a) =>
        {
            if (running)
                engine.Cancel.Cancel();
            else
                Close();
        };
        FormClosing += (s, a) =>
        {
            if (running)
            {
                engine.Cancel.Cancel();
                a.Cancel = true;
            }
        };
    }
    async void Execute(object sender, EventArgs args)
    {
        try
        {
            int op = action.SelectedIndex;
            if (String.IsNullOrWhiteSpace(root.Text) || String.IsNullOrWhiteSpace(site.Text))
                throw new IOException("Заполните пути установки.");
            if (op != 2 && File.Exists(Installation.Pointer(root.Text)) &&
                MessageBox.Show("На время смены версии сервер будет остановлен. Продолжить?", "EvilEye",
                                MessageBoxButtons.YesNo) != DialogResult.Yes)
                return;
            if (op == 2 && MessageBox.Show("Удалить программу и сохранить данные?", "EvilEye",
                                           MessageBoxButtons.YesNo) != DialogResult.Yes)
                return;
            engine.Root = Path.GetFullPath(root.Text.Trim());
            engine.Site = Path.GetFullPath(site.Text.Trim());
            engine.Auto = auto.Checked;
            engine.Password = password.Text;
            engine.DbHost = host.Text;
            engine.DbName = database.Text;
            engine.DbUser = user.Text;
            engine.Port = int.Parse(port.Text);
            if (engine.Port < 1 || engine.Port > 65535)
                throw new Exception("Проверьте порт.");
            if ((auto.Checked || db.SelectedIndex == 2 || Installation.Read(engine.Root)?.Automatic == true) &&
                !new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator))
            {
                if (MessageBox.Show("Для службы PostgreSQL или автозапуска нужны права администратора. Открыть " +
                                    "мастер заново с повышением прав?",
                                    "EvilEye", MessageBoxButtons.YesNo) == DialogResult.Yes)
                {
                    Process.Start(
                        new ProcessStartInfo(Application.ExecutablePath) { Verb = "runas", UseShellExecute = true });
                    Close();
                }
                return;
            }
            running = true;
            go.Enabled = false;
            foreach (Control c in panel.Controls)
                if (c is TextBox || c is ComboBox || c is CheckBox)
                    c.Enabled = c == output;
            await Task.Run(() =>
                           {
                               if (op == 0)
                                   engine.Install();
                               else if (op == 1)
                                   engine.Rollback();
                               else
                                   engine.Remove();
                           });
            Log("Готово.");
            cancel.Text = "Закрыть";
            if (op != 2 && MessageBox.Show("Открыть веб-интерфейс EvilEye?", "EvilEye", MessageBoxButtons.YesNo) ==
                               DialogResult.Yes)
                Process.Start(Installation.Url);
        }
        catch (Exception ex)
        {
            Log(ex.Message);
            MessageBox.Show(ex.Message, "EvilEye");
            go.Enabled = !engine.Cancel.IsCancellationRequested;
        }
        finally
        {
            running = false;
            if (go.Enabled)
            {
                foreach (Control c in panel.Controls)
                    c.Enabled = true;
                RefreshOptions();
            }
        }
    }
}
static class Program
{
    [STAThread]
    public static int Main(string[] args)
    {
        if (args.Contains("/internal-gpu-probe"))
            return GpuProbe.RunProbeProcess();
        bool batch = args.Contains("/verify") || args.Contains("/smoke");
        try
        {
            if (!batch)
            {
                var code = DpiBootstrap.Run(args);
                if (code.HasValue)
                    return code.Value;
            }
            using (var single = new Mutex(false, @"Local\EvilEyeSetup-Windows-x64"))
            {
                try
                {
                    if (!single.WaitOne(0))
                        throw new IOException("Другой мастер уже запущен.");
                }
                catch (AbandonedMutexException)
                {
                }
                var e = new Engine();
                var here = Path.GetDirectoryName(Application.ExecutablePath);
                e.Root = File.Exists(Installation.Pointer(here))
                             ? here
                             : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                                            "Programs", "EvilEye");
                e.Site = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "EvilEyeSite");
                if (batch)
                {
                    var dest = Path.GetFullPath(args[1]);
                    if (!File.Exists(Path.Combine(dest, ".evileye-test")))
                        throw new IOException("Missing test marker");
                    e.Log = s =>
                    { lock (e) File.AppendAllText(Path.Combine(dest, "test.log"), s + Environment.NewLine); };
                    e.Root = Path.Combine(dest, "app");
                    e.Site = Path.Combine(dest, "site");
                    if (args.Contains("/cuda"))
                        e.Profile = "cuda";
                    if (args.Contains("/verify"))
                        e.Fetch(Path.Combine(dest, "verified"));
                    else if (args.Contains("/test-task"))
                    {
                        var app = Installation.Read(e.Root);
                        if (app.Automatic || app.Owner() != 0)
                            throw new IOException("An idle manual test install is required.");
                        e.Schedule(app, true);
                        try
                        {
                            int rc = Proc.Run("schtasks.exe", new[] { "/Run", "/TN", app.TaskName }, dest, e.Log);
                            if (rc != 0)
                                throw new IOException("Cannot run scheduled task.");
                            for (int i = 0; i < 180 && app.Owner() == 0; i++)
                                Thread.Sleep(1000);
                            if (app.Owner() == 0 || !app.Ready())
                                throw new IOException("Scheduled server failed.");
                            e.Log("Scheduled task OK");
                        }
                        finally
                        {
                            e.Schedule(app, false);
                            if (app.Owner() != 0)
                                Process.GetProcessById(app.Owner()).Kill();
                        }
                    }
                    else if (args.Contains("/remove"))
                        e.Remove();
                    else if (args.Contains("/rollback"))
                    {
                        e.Rollback();
                        Installation.Read(e.Root).RequestStop();
                    }
                    else
                    {
                        e.Install();
                        var app = Installation.Read(e.Root);
                        int owned = app.Owner();
                        if (owned == 0 || !app.Ready())
                            throw new IOException("Сервер недоступен.");
                        e.Log("Ready and HTTP UI verified.");
                        var process = Process.GetProcessById(owned);
                        if (String.Equals(process.MainModule.FileName, app.Python, StringComparison.OrdinalIgnoreCase))
                        {
                            process.Kill();
                            process.WaitForExit(15000);
                        }
                    }
                    return 0;
                }
                Application.EnableVisualStyles();
                Application.Run(new WizardForm(e, args.Contains("/remove")));
            }
            return 0;
        }
        catch (Exception ex)
        {
            if (!batch)
                MessageBox.Show(ex.ToString(), "EvilEye");
            else if (args.Length > 1 && File.Exists(Path.Combine(args[1], ".evileye-test")))
                File.AppendAllText(Path.Combine(args[1], "test.log"), ex.ToString());
            return 1;
        }
    }
}
}
