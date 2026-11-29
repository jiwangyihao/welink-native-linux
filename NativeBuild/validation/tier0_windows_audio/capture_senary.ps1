param([ValidateRange(1,10)][int]$Seconds=3,[Parameter(Mandatory=$true)][ValidatePattern('^senary-ps-[a-z0-9-]+$')][string]$Receipt)
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$root='C:\Users\34404\AppData\Local\WeLinkNativeAcceptance\WELINK-R461-E2E-2F27FC00\producers\native_audio'
$receiptPath=Join-Path $root ($Receipt+'.json');$wavPath=Join-Path $root ($Receipt+'.wav')
if((Test-Path $receiptPath)-or(Test-Path $wavPath)){throw 'Refusing live receipt replay'}
Add-Type @'
using System;using System.Text;using System.IO;using System.Threading;using System.Diagnostics;using System.Security.Cryptography;using System.Runtime.InteropServices;using System.Collections.Generic;
public static class SenaryCapture {
const string Endpoint="{0.0.1.00000000}.{44f36b89-adcd-48b7-a7c4-eb7eff65d575}";
[StructLayout(LayoutKind.Sequential,Pack=2)] struct Format{public ushort tag,channels;public uint rate,bytesPerSecond;public ushort align,bits,extra;}
[StructLayout(LayoutKind.Sequential)] struct Header{public IntPtr data;public uint length,recorded;public UIntPtr user;public uint flags,loops;public IntPtr next;public UIntPtr reserved;}
[DllImport("winmm.dll")] static extern uint waveInGetNumDevs();
[DllImport("winmm.dll")] static extern uint waveInMessage(IntPtr id,uint msg,IntPtr p1,UIntPtr p2);
[DllImport("winmm.dll")] static extern uint waveInOpen(out IntPtr h,uint id,ref Format f,UIntPtr cb,UIntPtr instance,uint flags);
[DllImport("winmm.dll")] static extern uint waveInGetID(IntPtr h,out uint id);
[DllImport("winmm.dll")] static extern uint waveInPrepareHeader(IntPtr h,IntPtr header,uint size);
[DllImport("winmm.dll")] static extern uint waveInUnprepareHeader(IntPtr h,IntPtr header,uint size);
[DllImport("winmm.dll")] static extern uint waveInAddBuffer(IntPtr h,IntPtr header,uint size);
[DllImport("winmm.dll")] static extern uint waveInStart(IntPtr h);
[DllImport("winmm.dll")] static extern uint waveInStop(IntPtr h);
[DllImport("winmm.dll")] static extern uint waveInReset(IntPtr h);
[DllImport("winmm.dll")] static extern uint waveInClose(IntPtr h);
[DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
[DllImport("advapi32.dll",SetLastError=true)] static extern bool OpenProcessToken(IntPtr p,uint access,out IntPtr t);
[DllImport("advapi32.dll",SetLastError=true)] static extern bool GetTokenInformation(IntPtr t,int kind,IntPtr b,uint size,out uint needed);
[DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
[DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
[DllImport("user32.dll")] static extern IntPtr GetThreadDesktop(uint t);
[DllImport("user32.dll")] static extern IntPtr GetProcessWindowStation();
[DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern bool GetUserObjectInformation(IntPtr h,int index,StringBuilder b,uint size,out uint needed);
static string ObjName(IntPtr h){uint n;var s=new StringBuilder(256);if(!GetUserObjectInformation(h,2,s,512,out n))throw new Exception("Cannot inspect desktop");return s.ToString();}
static uint TokenNumber(IntPtr t,int kind){uint n;GetTokenInformation(t,kind,IntPtr.Zero,0,out n);var b=Marshal.AllocHGlobal((int)n);try{if(!GetTokenInformation(t,kind,b,n,out n))throw new Exception("Cannot query token "+kind);return unchecked((uint)Marshal.ReadInt32(b));}finally{Marshal.FreeHGlobal(b);}}
static string TokenSid(IntPtr t,int kind){uint n;GetTokenInformation(t,kind,IntPtr.Zero,0,out n);var b=Marshal.AllocHGlobal((int)n);try{if(!GetTokenInformation(t,kind,b,n,out n))throw new Exception("Cannot query token SID");return new System.Security.Principal.SecurityIdentifier(Marshal.ReadIntPtr(b)).Value;}finally{Marshal.FreeHGlobal(b);}}
public static string Hash(byte[] data){using(var sha=SHA256.Create()){return BitConverter.ToString(sha.ComputeHash(data)).Replace("-","").ToLowerInvariant();}}
static string SidHash(string sid){var value=new System.Security.Principal.SecurityIdentifier(sid);var bytes=new byte[value.BinaryLength];value.GetBinaryForm(bytes,0);return Hash(bytes);}
public static Dictionary<string,object> Context(){IntPtr t;if(!OpenProcessToken(GetCurrentProcess(),8,out t))throw new Exception("No query token");try{var r=new Dictionary<string,object>();r["pid"]=Process.GetCurrentProcess().Id;r["image"]=Process.GetCurrentProcess().MainModule.FileName;r["startUtc"]=Process.GetCurrentProcess().StartTime.ToUniversalTime().ToString("o");r["userDigest"]=SidHash(TokenSid(t,1));r["integritySid"]=TokenSid(t,25);r["session"]=TokenNumber(t,12);r["elevated"]=TokenNumber(t,20)!=0;r["hasRestrictions"]=TokenNumber(t,21)!=0;r["isAppContainer"]=TokenNumber(t,29)!=0;r["windowStation"]=ObjName(GetProcessWindowStation());r["desktop"]=ObjName(GetThreadDesktop(GetCurrentThreadId()));return r;}finally{CloseHandle(t);}}
static string DeviceId(uint index){var size=Marshal.AllocHGlobal(8);try{Marshal.WriteInt64(size,0);if(waveInMessage(new IntPtr(index),0x812,size,UIntPtr.Zero)!=0)return null;uint bytes=unchecked((uint)Marshal.ReadInt32(size));if(bytes<2||bytes>32768||(bytes&1)!=0)return null;var text=Marshal.AllocHGlobal((int)bytes);try{if(waveInMessage(new IntPtr(index),0x811,text,new UIntPtr(bytes))!=0)return null;return Marshal.PtrToStringUni(text);}finally{Marshal.FreeHGlobal(text);}}finally{Marshal.FreeHGlobal(size);}}
static void Check(uint code,string operation){if(code!=0)throw new Exception(operation+" WinMM="+code);}
public static Dictionary<string,object> Capture(int seconds,string path){var r=new Dictionary<string,object>();r["exactEndpoint"]=Endpoint;r["defaultEndpointUsed"]=false;r["started"]=false;r["requestedSeconds"]=seconds;IntPtr h=IntPtr.Zero,data=IntPtr.Zero,header=IntPtr.Zero;bool prepared=false,started=false;var cleanup=new Dictionary<string,object>();try{uint selected=uint.MaxValue;for(uint i=0;i<waveInGetNumDevs();i++){if(String.Equals(DeviceId(i),Endpoint,StringComparison.OrdinalIgnoreCase)){if(selected!=uint.MaxValue)throw new Exception("Ambiguous exact endpoint");selected=i;}}if(selected==uint.MaxValue)throw new Exception("Exact Senary microphone unavailable; no fallback");r["winmmId"]=selected;var f=new Format{tag=1,channels=1,rate=48000,bytesPerSecond=96000,align=2,bits=16,extra=0};Check(waveInOpen(out h,selected,ref f,UIntPtr.Zero,UIntPtr.Zero,0),"waveInOpen");uint actual;Check(waveInGetID(h,out actual),"waveInGetID");if(!String.Equals(DeviceId(actual),Endpoint,StringComparison.OrdinalIgnoreCase))throw new Exception("Opened endpoint differs");int length=seconds*96000;data=Marshal.AllocHGlobal(length);header=Marshal.AllocHGlobal(Marshal.SizeOf(typeof(Header)));var value=new Header{data=data,length=(uint)length};Marshal.StructureToPtr(value,header,false);uint hs=(uint)Marshal.SizeOf(typeof(Header));Check(waveInPrepareHeader(h,header,hs),"prepare");prepared=true;Check(waveInAddBuffer(h,header,hs),"add buffer");Check(waveInStart(h),"start");started=true;r["started"]=true;var clock=Stopwatch.StartNew();while(true){value=(Header)Marshal.PtrToStructure(header,typeof(Header));if((value.flags&1)!=0)break;if(clock.Elapsed.TotalSeconds>seconds+3)throw new TimeoutException("Bounded capture deadline");Thread.Sleep(10);}r["bufferCompleted"]=true;if(value.recorded>value.length||(value.recorded&1)!=0)throw new Exception("Invalid capture length");var pcm=new byte[value.recorded];Marshal.Copy(data,pcm,0,pcm.Length);long sum=0;int peak=0;for(int i=0;i<pcm.Length;i+=2){int s=(short)(pcm[i]|pcm[i+1]<<8);peak=Math.Max(peak,Math.Abs(s));sum+=(long)s*s;}using(var stream=new FileStream(path,FileMode.CreateNew,FileAccess.Write,FileShare.Read)){using(var writer=new BinaryWriter(stream)){writer.Write(Encoding.ASCII.GetBytes("RIFF"));writer.Write(36+pcm.Length);writer.Write(Encoding.ASCII.GetBytes("WAVEfmt "));writer.Write(16);writer.Write((ushort)1);writer.Write((ushort)1);writer.Write(48000);writer.Write(96000);writer.Write((ushort)2);writer.Write((ushort)16);writer.Write(Encoding.ASCII.GetBytes("data"));writer.Write(pcm.Length);writer.Write(pcm);}}r["capturedBytes"]=pcm.Length;r["capturedFrames"]=pcm.Length/2;r["capturedSeconds"]=pcm.Length/96000.0;r["sampleRate"]=48000;r["channels"]=1;r["bitsPerSample"]=16;r["pcmSha256"]=Hash(pcm);r["peak"]=peak/32768.0;r["rms"]=Math.Sqrt((double)sum/Math.Max(1,pcm.Length/2))/32768.0;r["wav"]=path;r["success"]=pcm.Length==length;}catch(Exception e){r["error"]=e.Message;r["success"]=false;}finally{if(h!=IntPtr.Zero){if(started)cleanup["stop"]=waveInStop(h);cleanup["reset"]=waveInReset(h);if(prepared)cleanup["unprepare"]=waveInUnprepareHeader(h,header,(uint)Marshal.SizeOf(typeof(Header)));cleanup["close"]=waveInClose(h);}bool closed=h==IntPtr.Zero||(cleanup.ContainsKey("close")&&(uint)cleanup["close"]==0);if(closed){if(header!=IntPtr.Zero)Marshal.FreeHGlobal(header);if(data!=IntPtr.Zero)Marshal.FreeHGlobal(data);}r["nativeCleanup"]=cleanup;r["buffersFreed"]=closed;}return r;}
}
'@
$r=[ordered]@{operation='Exact Senary capture in separately authorized PowerShell caller';pythonPermissionUnchanged=$true;permissionRequested=$false;privacyChanged=$false;volumeChanged=$false;peerAcceptance=$false;seconds=$Seconds}
try{
 $r.context=[SenaryCapture]::Context()
 if($r.context.userDigest-ne 'cf53b147f3a044485d7aacc58a20b66f927f6f67b77c12c34a052a9acbc1f5cf'-or $r.context.session-ne 1-or $r.context.elevated-or $r.context.integritySid-ne 'S-1-16-8192'-or $r.context.windowStation-ne 'WinSta0'-or $r.context.desktop-ne 'Default'-or $r.context.isAppContainer){throw 'Wrong actual capture process context'}
 $r.microphoneCapability=[Windows.Security.Authorization.AppCapabilityAccess.AppCapability,Windows.Security.Authorization.AppCapabilityAccess,ContentType=WindowsRuntime]::Create('microphone').CheckAccess().ToString()
 if($r.microphoneCapability-ne 'Allowed'){throw 'Actual PowerShell caller does not have microphone permission; no request or capture'}
 $r.capture=[SenaryCapture]::Capture($Seconds,$wavPath)
 $cleanupFailures=@($r.capture.nativeCleanup.Values | Where-Object { $_ -ne 0 })
 $r.success=$r.capture.success -and $r.capture.buffersFreed -and $cleanupFailures.Count -eq 0
}catch{$r.error=$_.Exception.Message;$r.success=$false}
$r|ConvertTo-Json -Depth 8|Set-Content -LiteralPath $receiptPath -Encoding UTF8
$r|ConvertTo-Json -Depth 8
if(!$r.success){exit 1}
