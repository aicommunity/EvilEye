using System;
using System.IO;
using System.Windows.Forms;
using System.Threading;
namespace EvilEye.Setup
{
static class Launcher
{
    [STAThread]
    public static int Main(string[] args)
    {
        bool auto = args.Length == 1 && args[0] == "--boot";
        try
        {
            string root = Path.GetDirectoryName(Application.ExecutablePath);
            var app = Installation.Read(root);
            using (var mutex = new Mutex(false, @"Global\EvilEyeLaunch-" + app.Id))
            {
                try
                {
                    if (!mutex.WaitOne(90000))
                        throw new TimeoutException();
                }
                catch (AbandonedMutexException)
                {
                }
                try
                {
                    app.Start(!auto);
                }
                finally
                {
                    mutex.ReleaseMutex();
                }
            }
            return 0;
        }
        catch (Exception e)
        {
            if (!auto)
                MessageBox.Show(e.Message, "EvilEye");
            return 1;
        }
    }
}
}
