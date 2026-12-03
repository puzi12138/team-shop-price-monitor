using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Windows.Forms;

internal static class PortableLauncher
{
    private const string WindowTitle = "二车三车价格监控";

    [STAThread]
    public static int Main()
    {
        try
        {
            string package = AppDomain.CurrentDomain.BaseDirectory;
            string app = Path.Combine(package, "app");
            string entry = Path.Combine(app, "main.py");
            string python = Path.Combine(package, "runtime", "python.exe");
            if (!File.Exists(entry) || !File.Exists(python))
            {
                MessageBox.Show(
                    "请先解压整个压缩包，再双击解压文件夹里的程序。",
                    WindowTitle, MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return 1;
            }

            var settings = new ProcessStartInfo
            {
                FileName = python,
                Arguments = "-I -B -X utf8 \"" + entry + "\"",
                WorkingDirectory = app,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardError = true,
                StandardErrorEncoding = Encoding.UTF8
            };
            using (Process child = Process.Start(settings))
            {
                string error = child.StandardError.ReadToEnd().Trim();
                child.WaitForExit();
                if (child.ExitCode != 0)
                {
                    MessageBox.Show(
                        "程序启动失败（退出代码 " + child.ExitCode + "）。\n" + error,
                        WindowTitle, MessageBoxButtons.OK, MessageBoxIcon.Error);
                }
                return child.ExitCode;
            }
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, WindowTitle, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
