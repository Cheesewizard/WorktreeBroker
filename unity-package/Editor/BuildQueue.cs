using System;
using System.IO;
using System.Linq;
using UnityEditor;
using UnityEditor.Build.Reporting;
using UnityEngine;

namespace WorktreeBroker.Editor
{
	/// <summary>
	/// Marks the one static method that builds the player for the broker's build queue, so a project builds its own way
	/// (pin a target, add defines, copy extra files, run steps after the build). Signature:
	/// <c>static BuildReport Build(BuildPlayerOptions options)</c>. The queue passes options already filled in (the
	/// enabled scenes, the requested output path and target, Development when asked) and records the returned report.
	/// Without a handler the queue calls <see cref="BuildPipeline.BuildPlayer(BuildPlayerOptions)"/> itself.
	/// </summary>
	[AttributeUsage(AttributeTargets.Method)]
	public sealed class BuildHandlerAttribute : Attribute
	{
	}

	/// <summary>
	/// The broker's build queue (docs/builds.md). Each request is its own file, so two chats asking at once can't overwrite
	/// each other (a single request file loses one of them). Requests are built one at a time, oldest first, only while the
	/// editor is idle: not in Play mode, not compiling, not already building. Files, all in Library/WorktreeBroker/builds:
	/// <c>&lt;id&gt;.request.json</c> (written by the broker), renamed to <c>&lt;id&gt;.building.json</c> while it builds, then
	/// <c>&lt;id&gt;.result.json</c> (written here). The editor only imports changed scripts when focused, so a request first
	/// refreshes the asset database and waits for two polls in a row without compilation; the build uses the files on disk.
	/// </summary>
	[InitializeOnLoad]
	public static class BuildQueue
	{
		private const double POLL_SECONDS = 1.0;
		private static double nextPoll;
		private static int quietPolls;

		[Serializable]
		private class Request
		{
			public string id;
			public string output;
			public bool development;
			public string target;
			public string requested_by;
		}

		[Serializable]
		private class Result
		{
			public string id;
			public bool ok;
			public string result;
			public string output;
			public string target;
			public bool development;
			public string handler;
			public long bytes;
			public double seconds;
			public double finished;
			public string[] errors;
		}

		public static string Folder => BrokerFiles.PathOf("builds");

		static BuildQueue()
		{
			EditorApplication.update += Poll;
			EditorApplication.delayCall += FailInterrupted;
		}

		/// <summary>A build the editor was killed in the middle of stays ".building"; report it instead of leaving it.</summary>
		private static void FailInterrupted()
		{
			if (BuildPipeline.isBuildingPlayer || !Directory.Exists(Folder)) return;
			foreach (var path in Directory.GetFiles(Folder, "*.building.json"))
			{
				var request = Read(path);
				Write(new Result { id = request?.id ?? IdOf(path), ok = false, result = "Interrupted",
					output = request?.output, errors = new[] { "The editor stopped (or reloaded) during this build." } });
				File.Delete(path);
			}
		}

		private static void Poll()
		{
			if (EditorApplication.timeSinceStartup < nextPoll) return;
			nextPoll = EditorApplication.timeSinceStartup + POLL_SECONDS;
			if (!Directory.Exists(Folder)) return;
			var next = Directory.GetFiles(Folder, "*.request.json").OrderBy(File.GetLastWriteTimeUtc).FirstOrDefault();
			if (next == null) return;
			if (EditorApplication.isPlayingOrWillChangePlaymode || BuildPipeline.isBuildingPlayer) return;

			AssetDatabase.Refresh();
			if (EditorApplication.isCompiling || EditorApplication.isUpdating)
			{
				quietPolls = 0;
				return;
			}
			if (++quietPolls < 2) return;
			quietPolls = 0;

			var building = next.Replace(".request.json", ".building.json");
			try
			{
				File.Move(next, building);
			}
			catch (IOException)
			{
				return; // the broker is still writing it, or it was withdrawn; try again next poll
			}
			var request = Read(building);
			Write(Build(request, IdOf(building)));
			File.Delete(building);
		}

		private static Result Build(Request request, string id)
		{
			var result = new Result { id = id, output = request?.output, development = request?.development ?? false };
			try
			{
				if (request == null || string.IsNullOrWhiteSpace(request.output))
					throw new ArgumentException("The request names no output path.");
				var target = string.IsNullOrWhiteSpace(request.target)
					? EditorUserBuildSettings.activeBuildTarget
					: (BuildTarget)Enum.Parse(typeof(BuildTarget), request.target, true);
				var options = new BuildPlayerOptions
				{
					scenes = EditorBuildSettings.scenes.Where(scene => scene.enabled).Select(scene => scene.path).ToArray(),
					locationPathName = request.output,
					target = target,
					targetGroup = BuildPipeline.GetBuildTargetGroup(target),
					options = request.development ? BuildOptions.Development : BuildOptions.None,
				};
				result.target = target.ToString();

				var handlers = TypeCache.GetMethodsWithAttribute<BuildHandlerAttribute>().ToArray();
				if (handlers.Length > 1)
					throw new InvalidOperationException("More than one [BuildHandler]: " +
						string.Join(", ", handlers.Select(method => method.DeclaringType?.FullName + "." + method.Name)));
				BuildReport report;
				if (handlers.Length == 1)
				{
					var handler = handlers[0];
					result.handler = handler.DeclaringType?.FullName + "." + handler.Name;
					if (!handler.IsStatic || handler.ReturnType != typeof(BuildReport)
						|| handler.GetParameters().Length != 1 || handler.GetParameters()[0].ParameterType != typeof(BuildPlayerOptions))
						throw new InvalidOperationException($"[BuildHandler] {result.handler} must be static BuildReport Build(BuildPlayerOptions).");
					report = (BuildReport)handler.Invoke(null, new object[] { options });
				}
				else
				{
					report = BuildPipeline.BuildPlayer(options);
				}

				var summary = report.summary;
				result.ok = summary.result == BuildResult.Succeeded;
				result.result = summary.result.ToString();
				result.bytes = (long)summary.totalSize;
				result.seconds = Math.Round(summary.totalTime.TotalSeconds, 1);
				result.errors = report.steps.SelectMany(step => step.messages)
					.Where(message => message.type == LogType.Error || message.type == LogType.Exception)
					.Select(message => message.content).Take(50).ToArray();
			}
			catch (Exception exception)
			{
				var inner = exception is System.Reflection.TargetInvocationException { InnerException: { } cause } ? cause : exception;
				result.ok = false;
				result.result = "Failed";
				result.errors = new[] { inner.ToString() };
			}
			return result;
		}

		private static string IdOf(string path)
		{
			var name = Path.GetFileName(path);
			return name.Substring(0, name.IndexOf('.'));
		}

		private static Request Read(string path)
		{
			try
			{
				return JsonUtility.FromJson<Request>(File.ReadAllText(path));
			}
			catch (Exception)
			{
				return null;
			}
		}

		private static void Write(Result result)
		{
			result.finished = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;
			result.errors ??= Array.Empty<string>();
			var path = Path.Combine(Folder, result.id + ".result.json");
			File.WriteAllText(path + ".tmp", JsonUtility.ToJson(result, true));
			if (File.Exists(path)) File.Delete(path);
			File.Move(path + ".tmp", path);
		}
	}
}
