import { useEffect, useState } from "react";
import {
  Clock3,
  Download,
  FileCode2,
  HardDriveDownload,
  History,
  Plus,
  Search,
  Square,
  Terminal,
  Trash2,
  TriangleAlert,
} from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  api,
  getToken,
  type DesktopTool,
  type DesktopToolRun,
} from "../lib/api";
import {
  Badge,
  Button,
  Card,
  Dialog,
  Field,
  Input,
  Select,
  Sheet,
} from "../components/ui";
import { cn, errorMessage, formatBytes, formatTime } from "../lib/utils";
import { useCan } from "../lib/session";
import { notifyBad, notifyOk } from "../lib/toast";

const statusText: Record<DesktopTool["status"], string> = {
  not_downloaded: "未下载",
  downloading: "下载中",
  downloaded: "已下载",
  failed: "失败",
};
const statusTone: Record<
  DesktopTool["status"],
  "mist" | "warn" | "ok" | "bad"
> = {
  not_downloaded: "mist",
  downloading: "warn",
  downloaded: "ok",
  failed: "bad",
};

function ToolEditDialog({
  tool,
  onClose,
}: {
  tool: DesktopTool;
  onClose: () => void;
}) {
  const canScriptEdit = useCan("tools:script_edit");
  const queryClient = useQueryClient();
  const [name, setName] = useState(tool.name);
  const [description, setDescription] = useState(tool.description);
  const [platform, setPlatform] = useState(tool.platform);
  const [script, setScript] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    if (!canScriptEdit) return;
    void api
      .desktopToolScript(tool.id)
      .then((result) => setScript(result.script))
      .catch((caught) => setError(errorMessage(caught, "脚本读取失败")));
  }, [canScriptEdit, tool.id]);
  async function save() {
    try {
      await api.updateDesktopTool(tool.id, { name, description, platform });
      if (canScriptEdit) {
        await api.saveDesktopToolScript(tool.id, script);
      }
      await queryClient.invalidateQueries({ queryKey: ["desktop-tools"] });
      notifyOk("工具配置已保存");
      onClose();
    } catch (caught) {
      setError(errorMessage(caught, "保存失败"));
    }
  }
  return (
    <Sheet
      title={`编辑 ${tool.name}`}
      onClose={onClose}
      size="lg:max-w-3xl"
      mobileFull
      footer={
        <div className="flex flex-col gap-2">
          {error ? (
            <div className="text-sm text-danger" role="alert">
              {error}
            </div>
          ) : null}
          {/* 移动端取消/保存同排，避免长表单里两个整宽按钮各占一行 */}
          <div className="flex items-center justify-end gap-2">
            <Button variant="ghost" className="flex-1 sm:flex-none" onClick={onClose}>
              取消
            </Button>
            <Button className="flex-1 sm:flex-none" onClick={() => void save()}>
              保存配置
            </Button>
          </div>
        </div>
      }
    >
      <div className="grid gap-4">
        <div className="grid gap-3 md:grid-cols-2">
          <Field label="名称">
            <Input
              value={name}
              onChange={(event) => setName(event.target.value)}
            />
          </Field>
          <Field label="平台">
            <Select
              value={platform}
              onChange={(event) => setPlatform(event.target.value)}
            >
              <option value="windows">Windows</option>
              <option value="mac">macOS</option>
              <option value="linux">Linux</option>
            </Select>
          </Field>
        </div>
        <Field label="描述">
          <Input
            value={description}
            onChange={(event) => setDescription(event.target.value)}
          />
        </Field>
        {canScriptEdit ? (
          <Field label="Python 脚本">
            <textarea
              value={script}
              onChange={(event) => setScript(event.target.value)}
              className="min-h-72 w-full rounded-md border border-line-strong bg-control p-3 font-mono text-xs text-paper outline-none focus:border-signal focus:ring-2 focus:ring-signal/20"
              spellCheck={false}
            />
          </Field>
        ) : null}
      </div>
    </Sheet>
  );
}

function ToolLogDialog({
  tool,
  onClose,
}: {
  tool: DesktopTool;
  onClose: () => void;
}) {
  const [lines, setLines] = useState<string[]>([]);
  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      const response = await fetch(`/api/admin/tools/${tool.id}/events`, {
        headers: { 'X-GW-Client': 'web', Authorization: `Bearer ${getToken()}` },
        signal: controller.signal,
      });
      if (!response.body) return;
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      try {
        while (!controller.signal.aborted) {
          const chunk = await reader.read();
          if (chunk.done) break;
          buffer += decoder.decode(chunk.value, { stream: true });
          const parts = buffer.split("\n\n");
          buffer = parts.pop() || "";
          for (const part of parts) {
            const data = part
              .split("\n")
              .find((line) => line.startsWith("data: "));
            if (data)
              setLines((current) => [
                ...current,
                JSON.parse(data.slice(6)).line,
              ]);
          }
        }
      } catch {
        /* 对话框关闭时终止读取 */
      }
    })();
    return () => controller.abort();
  }, [tool.id]);
  return (
    <Dialog
      title={`${tool.name} · 执行日志`}
      onClose={onClose}
      className="max-w-3xl"
    >
      <div className="max-h-[55vh] overflow-auto rounded-md border border-line bg-ink p-3 font-mono text-xs leading-6 text-mist">
        {lines.length
          ? lines.map((line, index) => (
              <div key={`${index}-${line}`}>{line}</div>
            ))
          : "等待脚本输出…"}
      </div>
    </Dialog>
  );
}

function ToolHistoryDialog({
  tool,
  onClose,
}: {
  tool: DesktopTool;
  onClose: () => void;
}) {
  const [selected, setSelected] = useState<DesktopToolRun | null>(null);
  const { data: runs = [], isLoading } = useQuery({
    queryKey: ["desktop-tool-runs", tool.id],
    queryFn: () => api.desktopToolRuns(tool.id),
  });
  const detail = useQuery({
    queryKey: ["desktop-tool-run", tool.id, selected?.id],
    queryFn: () => api.desktopToolRun(tool.id, selected!.id),
    enabled: selected !== null,
  });
  const runStatus: Record<DesktopToolRun["status"], string> = {
    running: "执行中",
    downloaded: "成功",
    failed: "失败",
    stopped: "已停止",
  };
  return (
    <Dialog
      title={`${tool.name} · 执行历史`}
      onClose={onClose}
      className="max-w-4xl"
    >
      <div className="grid gap-4 md:grid-cols-[minmax(12rem,0.8fr)_minmax(0,1.7fr)]">
        <div className="max-h-[55vh] space-y-2 overflow-auto">
          {isLoading ? <div className="text-sm text-mist">加载中…</div> : null}
          {!isLoading && !runs.length ? (
            <div className="text-sm text-mist">暂无执行记录</div>
          ) : null}
          {runs.map((run) => (
            <button
              key={run.id}
              type="button"
              onClick={() => setSelected(run)}
              className={`w-full rounded-md border p-3 text-left transition ${selected?.id === run.id ? "border-signal/70 bg-panel-2" : "border-line bg-ink hover:border-mist/50"}`}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono text-xs text-paper">#{run.id}</span>
                <Badge
                  tone={
                    run.status === "downloaded"
                      ? "ok"
                      : run.status === "running"
                        ? "warn"
                        : "bad"
                  }
                >
                  {runStatus[run.status]}
                </Badge>
              </div>
              <div className="mt-2 flex items-center gap-1 text-xs text-mist">
                <Clock3 size={13} />
                {formatTime(run.started_at)}
              </div>
              {run.error_message ? (
                <div className="mt-2 line-clamp-2 text-xs text-danger">
                  {run.error_message}
                </div>
              ) : null}
            </button>
          ))}
        </div>
        <div className="max-h-[55vh] overflow-auto rounded-md border border-line bg-ink p-3 font-mono text-xs leading-6 text-mist">
          {detail.isFetching
            ? "加载日志中…"
            : detail.data?.lines.length
              ? detail.data.lines.map((line, index) => (
                  <div key={`${index}-${line}`}>{line}</div>
                ))
              : selected
                ? "该执行没有输出日志"
                : "选择一条执行记录查看日志"}
        </div>
      </div>
    </Dialog>
  );
}

function ToolCreateDialog({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient();
  const [toolId, setToolId] = useState("");
  const [platform, setPlatform] = useState("windows");
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [script, setScript] = useState(
    "import json, pathlib, sys\n\npayload = json.loads(sys.argv[1])\n# 下载文件后打印最终 JSON\n",
  );
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);

  async function save() {
    if (!toolId.trim() || !name.trim() || !script.trim()) {
      setError("请填写工具 ID、名称和 Python 脚本");
      return;
    }
    setPending(true);
    setError("");
    try {
      await api.createDesktopTool({
        tool_id: toolId.trim(),
        platform,
        name: name.trim(),
        description: description.trim(),
        script,
      });
      await queryClient.invalidateQueries({ queryKey: ["desktop-tools"] });
      notifyOk("工具已登记");
      onClose();
    } catch (caught) {
      setError(errorMessage(caught, "登记失败"));
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog title="登记桌面工具" onClose={onClose} className="max-w-3xl">
      <div className="grid gap-4">
        <div className="grid gap-3 md:grid-cols-3">
          <Field label="工具 ID">
            <Input
              value={toolId}
              onChange={(event) => setToolId(event.target.value)}
              placeholder="chatgpt"
            />
          </Field>
          <Field label="平台">
            <Select
              value={platform}
              onChange={(event) => setPlatform(event.target.value)}
            >
              <option value="windows">Windows</option>
              <option value="mac">macOS</option>
              <option value="linux">Linux</option>
            </Select>
          </Field>
          <Field label="名称">
            <Input
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="ChatGPT Desktop"
            />
          </Field>
        </div>
        <Field label="描述">
          <Input
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            placeholder="工具说明"
          />
        </Field>
        <Field label="Python 脚本">
          <textarea
            value={script}
            onChange={(event) => setScript(event.target.value)}
            className="min-h-72 w-full rounded-md border border-line-strong bg-control p-3 font-mono text-xs text-paper outline-none focus:border-signal focus:ring-2 focus:ring-signal/20"
            spellCheck={false}
          />
        </Field>
        <p className="text-xs leading-5 text-mist">
          脚本启动参数是 JSON：tool_id、platform、output_dir。结束时请向 stdout
          打印包含 status、file_path、file_size、version、error_message 的最终
          JSON。
        </p>
        {error ? <div className="text-sm text-danger">{error}</div> : null}
        <div className="flex justify-end gap-2">
          <Button variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button disabled={pending} onClick={() => void save()}>
            {pending ? "登记中…" : "登记工具"}
          </Button>
        </div>
      </div>
    </Dialog>
  );
}

export function ToolsPage() {
  const canCreate = useCan('tools:create')
  const canUpdate = useCan('tools:update')
  const canDelete = useCan('tools:delete')
  const canRun = useCan('tools:run')
  const canStop = useCan('tools:stop')
  const queryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const [edit, setEdit] = useState<DesktopTool | null>(null);
  const [logs, setLogs] = useState<DesktopTool | null>(null);
  const [history, setHistory] = useState<DesktopTool | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const { data = [], isFetching } = useQuery({
    queryKey: ["desktop-tools"],
    queryFn: api.desktopTools,
    // 仅在确有下载中的工具时轮询，空闲时不再固定 1.5s 请求一次
    refetchInterval: (query) =>
      (query.state.data ?? []).some((item) => item.status === "downloading") ? 1500 : false,
  });
  const items = data.filter((item) =>
    `${item.name} ${item.description} ${item.platform}`
      .toLowerCase()
      .includes(search.toLowerCase()),
  );
  const preDownload = useMutation({
    mutationFn: api.preDownloadTool,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["desktop-tools"] });
      notifyOk("已开始更新缓存");
    },
    onError: (caught) => notifyBad(errorMessage(caught, "更新缓存失败")),
  });
  const stopDownload = useMutation({
    mutationFn: api.stopDownloadTool,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["desktop-tools"] });
      notifyOk("已停止下载");
    },
    onError: (caught) => notifyBad(errorMessage(caught, "停止失败")),
  });
  const deleteTool = useMutation({
    mutationFn: api.deleteDesktopTool,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["desktop-tools"] });
      notifyOk("工具已删除");
    },
    onError: (caught) => notifyBad(errorMessage(caught, "删除失败")),
  });
  function remove(tool: DesktopTool) {
    if (window.confirm(`确定删除工具“${tool.name}”吗？相关脚本、缓存和执行历史都会被删除。`)) {
      deleteTool.mutate(tool.id);
    }
  }
  async function download(tool: DesktopTool) {
    try {
      const { url } = await api.downloadDesktopTool(tool.id);
      window.open(url, "_blank", "noopener,noreferrer");
      notifyOk("已开始下载");
    } catch (caught) {
      notifyBad(errorMessage(caught, "下载失败"));
    }
  }
  const counts = {
    total: data.length,
    downloaded: data.filter((item) => item.status === "downloaded").length,
    active: data.filter((item) => item.status === "downloading").length,
  };
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold">工具中心</h1>
          <p className="mt-1 text-sm text-mist">
            配置桌面工具脚本，预下载到服务器缓存后交付安装包。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge tone="info">
            <Terminal size={14} />
            脚本执行最长 60 分钟
          </Badge>
{canCreate ? (
          <Button onClick={() => setCreateOpen(true)}>
            <Plus size={16} />
            登记工具
          </Button>
) : null}
        </div>
      </div>
      {/* 宽屏时统计与搜索并作一行，避免把工具卡片挤到首屏之外 */}
      <div className="grid gap-4 sm:grid-cols-3 xl:grid-cols-[repeat(3,minmax(0,1fr))_minmax(0,1.4fr)]">
        <Card>
          <div className="text-xs uppercase tracking-[0.16em] text-mist">
            工具总数
          </div>
          <div className="mt-3 font-mono text-3xl text-signal">
            {isFetching && !data.length ? "—" : counts.total}
          </div>
        </Card>
        <Card>
          <div className="text-xs uppercase tracking-[0.16em] text-mist">
            已缓存
          </div>
          <div className="mt-3 font-mono text-3xl text-info">
            {counts.downloaded}
          </div>
        </Card>
        <Card>
          <div className="text-xs uppercase tracking-[0.16em] text-mist">
            执行中
          </div>
          <div className="mt-3 font-mono text-3xl text-warn">
            {counts.active}
          </div>
        </Card>
        <Card className="flex flex-col justify-center sm:col-span-3 xl:col-span-1">
          <Field label="搜索工具">
            <div className="relative">
              <Search
                size={16}
                className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-mist"
              />
              <Input
                className="pl-9"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder="搜索名称、描述、平台"
              />
            </div>
          </Field>
        </Card>
      </div>
      <div className="grid min-w-0 gap-4 md:grid-cols-2 xl:grid-cols-3">
        {items.map((tool) => {
          const downloading = tool.status === "downloading";
          return (
            <Card
              key={tool.id}
              className="flex min-w-0 flex-col gap-3 transition-colors hover:border-mist/40"
            >
              <div className="flex min-w-0 items-start justify-between gap-3">
                <div className="min-w-0">
                  <h2
                    className="truncate text-lg font-semibold leading-6"
                    title={tool.name}
                  >
                    {tool.name}
                  </h2>
                  <code className="mt-1 block truncate font-mono text-xs text-mist">
                    {tool.tool_id} · {tool.platform}
                  </code>
                </div>
                <Badge tone={statusTone[tool.status]} className="shrink-0">
                  <span
                    className={cn(
                      "h-1.5 w-1.5 shrink-0 rounded-full bg-current",
                      downloading && "animate-pulse",
                    )}
                  />
                  {statusText[tool.status]}
                </Badge>
              </div>

              <p className="line-clamp-2 min-h-10 break-words text-sm leading-5 text-mist">
                {tool.description || "暂无描述"}
              </p>

              {tool.error_message ? (
                <div className="flex items-start gap-1.5 rounded-md border border-danger/25 bg-danger/[0.08] px-2.5 py-1.5 text-xs leading-5 text-danger">
                  <TriangleAlert size={13} className="mt-1 shrink-0" />
                  <span className="line-clamp-2 min-w-0 break-all">
                    {tool.error_message}
                  </span>
                </div>
              ) : null}

              <div className="mt-auto flex min-w-0 items-center justify-between gap-3 rounded-md bg-elevate px-2.5 py-1.5 font-mono text-[11px] text-mist">
                <span className="shrink-0">
                  {tool.file_size ? formatBytes(tool.file_size) : "尚未生成文件"}
                  {tool.version ? ` · v${tool.version}` : ""}
                </span>
                <span className="min-w-0 truncate" title={tool.script_name}>
                  {tool.script_name}
                </span>
              </div>

              {/* 一行两个按钮：窄屏也不会挤压换行 */}
              <div className="grid gap-2">
                <div className="flex gap-2">
{canUpdate ? (
                  <Button
                    variant="line"
                    className="min-w-0 flex-1"
                    onClick={() => setEdit(tool)}
                  >
                    <FileCode2 size={16} className="shrink-0" />
                    <span className="min-w-0 truncate">编辑</span>
                  </Button>
) : null}
                  {downloading ? (
                    canStop ? (
                      <Button
                        variant="danger"
                        className="min-w-0 flex-1"
                        disabled={stopDownload.isPending}
                        onClick={() => stopDownload.mutate(tool.id)}
                      >
                        <Square size={16} className="shrink-0" />
                        <span className="min-w-0 truncate">停止</span>
                      </Button>
                    ) : null
                  ) : canRun ? (
                    <Button
                      variant="line"
                      className="min-w-0 flex-1"
                      onClick={() => {
                        setLogs(tool);
                        preDownload.mutate(tool.id);
                      }}
                    >
                      <HardDriveDownload size={16} className="shrink-0" />
                      <span className="min-w-0 truncate">
                        {tool.status === "downloaded" ? "更新缓存" : "下载缓存"}
                      </span>
                    </Button>
                  ) : null}
                </div>
                <div className="flex gap-2">
                  {canRun ? (
                    <Button
                      className="min-w-0 flex-1"
                      disabled={tool.status !== "downloaded"}
                      onClick={() => void download(tool)}
                    >
                      <Download size={16} className="shrink-0" />
                      <span className="min-w-0 truncate">下载</span>
                    </Button>
                  ) : null}
{canDelete ? (
                  <Button
                    variant="danger"
                    aria-label={`删除 ${tool.name}`}
                    title="删除工具"
                    className="w-11 shrink-0 px-0 md:w-9"
                    disabled={deleteTool.isPending || downloading}
                    onClick={() => remove(tool)}
                  >
                    <Trash2 size={16} />
                  </Button>
) : null}
                </div>
              </div>

              <div className="flex items-center justify-between gap-3 text-xs">
                <button
                  type="button"
                  className="flex items-center gap-1 text-info hover:text-paper"
                  onClick={() => setHistory(tool)}
                >
                  <History size={14} />
                  执行历史
                </button>
                {downloading ? (
                  <button
                    type="button"
                    className="text-info hover:text-paper"
                    onClick={() => setLogs(tool)}
                  >
                    查看实时日志
                  </button>
                ) : null}
              </div>
            </Card>
          );
        })}
      </div>
      {createOpen ? (
        <ToolCreateDialog onClose={() => setCreateOpen(false)} />
      ) : null}
      {logs ? (
        <ToolLogDialog tool={logs} onClose={() => setLogs(null)} />
      ) : null}
      {history ? (
        <ToolHistoryDialog tool={history} onClose={() => setHistory(null)} />
      ) : null}
      {edit ? (
        <ToolEditDialog tool={edit} onClose={() => setEdit(null)} />
      ) : null}
    </div>
  );
}
