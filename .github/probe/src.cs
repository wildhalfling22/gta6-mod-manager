using System; using System.IO; using System.Windows.Forms; using System.Drawing; using System.Collections.Specialized;
class P { [STAThread] static void Main(string[] a) {
  string me = Path.GetFileName(Application.ExecutablePath).ToLower();
  if (me.Contains("launcher")) { File.WriteAllText(@"C:\played.txt", Environment.CurrentDirectory + " tcl=" + Environment.GetEnvironmentVariable("TCL_LIBRARY")); return; }
  var f = new Form { FormBorderStyle = FormBorderStyle.None, StartPosition = FormStartPosition.Manual, Bounds = new Rectangle(0, 0, 60, 40), TopMost = true, BackColor = Color.Yellow, ShowInTaskbar = false };
  f.MouseDown += (s, e) => { var d = new DataObject(); var c = new StringCollection(); c.AddRange(a); d.SetFileDropList(c); Console.WriteLine("drop result " + f.DoDragDrop(d, DragDropEffects.Copy | DragDropEffects.Move | DragDropEffects.Link)); Console.Out.Flush(); f.Close(); };
  Application.Run(f); } }
