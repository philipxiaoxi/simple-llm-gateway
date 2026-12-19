import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2, Plus, RefreshCw, ShieldCheck, Terminal, Trash2, Zap } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'

import {
  api,
  type AssistantExecutionMode,
  type AssistantModelPreset,
  type AssistantSettings,
} from '../../lib/api'
import { notifyBad, notifyOk } from '../../lib/toast'
import { cn } from '../../lib/utils'
import { Button, Dialog, Field, Input, Select, Switch } from '../ui'

type FormState = {
  enabled: boolean
  accountId: string
  model: string
  systemPrompt: string
  temperature: number
  maxTokens: number
  maxToolRounds: number
  historyLimit: number
  allowExternalMcp: boolean
  allowDeepseekWeb: boolean
  allowDeepseekMedia: boolean
  allowSandbox: boolean
  sandboxAllowNetwork: boolean
  sandboxRequireApproval: boolean
  defaultExecutionMode: AssistantExecutionMode
  modelPresets: AssistantModelPreset[]
}

function formFrom(settings: AssistantSettings): FormState {
  return {
    enabled: settings.enabled,
    accountId: settings.account_id ? String(settings.account_id) : '',
    model: settings.model,
    systemPrompt: settings.system_prompt,
    temperature: settings.temperature,
    maxTokens: settings.max_tokens,
    maxToolRounds: settings.max_tool_rounds,
    historyLimit: settings.history_message_limit,
    allowExternalMcp: settings.allow_external_mcp ?? true,
    allowDeepseekWeb: settings.allow_deepseek_web ?? false,
    allowDeepseekMedia: settings.allow_deepseek_media ?? false,
    allowSandbox: settings.allow_sandbox ?? false,
    sandboxAllowNetwork: settings.sandbox_allow_network ?? false,
    sandboxRequireApproval: settings.sandbox_require_approval ?? false,
    defaultExecutionMode: settings.default_execution_mode ?? 'approval',
    modelPresets: settings.model_presets ?? [],
  }
}

export function AssistantSettingsDialog({
  settings,
  onClose,
  onSaved,
}: {
  settings: AssistantSettings
  onClose: () => void
  onSaved: (settings: AssistantSettings) => void
}) {
  const queryClient = useQueryClient()
  const [form, setForm] = useState<FormState>(() => formFrom(settings))
  const [pending, setPending] = useState(false)
  const modelsQuery = useQuery({
    queryKey: ['assistant', 'models'],
    queryFn: api.assistantModels,
    staleTime: 60_000,
    retry: false,
  })
  const sandboxQuery = useQuery({
    queryKey: ['assistant', 'sandbox', 'status'],
    queryFn: api.assistantSandboxStatus,
    staleTime: 10_000,
    retry: false,
  })
  const sandboxStatus = sandboxQuery.data
  const accounts = modelsQuery.data?.items ?? []
  const selectedAccount = accounts.find((account) => String(account.id) === form.accountId)
  const modelOptions = useMemo(() => {
    const values = new Set<string>()
    if (form.model) values.add(form.model)
    for (const model of selectedAccount?.models ?? []) values.add(model)
    return [...values]
  }, [form.model, selectedAccount?.models])

  useEffect(() => {
    setForm(formFrom(settings))
  }, [settings])

  const update = <K extends keyof FormState>(key: K, value: FormState[K]) => {
    setForm((current) => ({ ...current, [key]: value }))
  }

  const addPreset = () => {
    const firstAcc = accounts.find((item) => item.status === 'active' && item.models.length > 0) ?? accounts[0]
    if (!firstAcc) return
    const next: AssistantModelPreset = {
      id: `preset_${Date.now().toString(36)}`,
      label: `预设 ${form.modelPresets.length + 1}`,
      account_id: firstAcc.id,
      model: firstAcc.models[0] ?? '',
    }
    update('modelPresets', [...form.modelPresets, next].slice(0, 8))
  }

  const updatePreset = (index: number, patch: Partial<AssistantModelPreset>) => {
    update(
      'modelPresets',
      form.modelPresets.map((item, idx) => (idx === index ? { ...item, ...patch } : item)),
    )
  }

  const removePreset = (index: number) => {
    update(
      'modelPresets',
      form.modelPresets.filter((_item, idx) => idx !== index),
    )
  }

  async function save() {
    setPending(true)
    try {
      const saved = await api.saveAssistantSettings({
        enabled: form.enabled,
        account_id: form.accountId ? Number(form.accountId) : null,
        model: form.model.trim(),
        system_prompt: form.systemPrompt,
        temperature: form.temperature,
        max_tokens: form.maxTokens,
        max_tool_rounds: form.maxToolRounds,
        history_message_limit: form.historyLimit,
        allow_external_mcp: form.allowExternalMcp,
        allow_deepseek_web: form.allowDeepseekWeb,
        allow_deepseek_media: form.allowDeepseekMedia,
        allow_sandbox: form.allowSandbox,
        sandbox_allow_network: form.sandboxAllowNetwork,
        sandbox_require_approval: form.sandboxRequireApproval,
        default_execution_mode: form.defaultExecutionMode,
        model_presets: form.modelPresets,
      })
      queryClient.setQueryData(['assistant', 'settings'], saved)
      void queryClient.invalidateQueries({ queryKey: ['assistant', 'sandbox', 'status'] })
      onSaved(saved)
      notifyOk('助手设置已保存')
      onClose()
    } catch (caught) {
      notifyBad(caught instanceof Error ? caught.message : '保存失败')
    } finally {
      setPending(false)
    }
  }

  return (
    <Dialog
      title="AI 助手设置"
      onClose={onClose}
      className="max-w-2xl"
      footer={
        <div className="flex items-center justify-between gap-3">
          <Link to="/accounts" className="text-xs text-mist transition-colors hover:text-signal">
            管理上游账号与模型
          </Link>
          <div className="flex gap-2">
            <Button type="button" variant="ghost" onClick={onClose}>
              取消
            </Button>
            <Button type="button" onClick={save} disabled={pending}>
              {pending ? <Loader2 size={14} className="animate-spin" /> : null}
              保存设置
            </Button>
          </div>
        </div>
      }
    >
      <div className="grid gap-4">
        <div className="flex items-center justify-between gap-3 rounded-xl border border-line bg-panel-2/60 px-3 py-2.5">
          <div className="min-w-0">
            <div className="text-sm font-medium text-paper">启用站内助手</div>
            <div className="mt-0.5 text-[11px] text-mist">停用后入口保留，会话暂停服务。</div>
          </div>
          <Switch checked={form.enabled} onCheckedChange={(value) => update('enabled', value)} />
        </div>

        <div className="flex flex-col gap-2.5 rounded-xl border border-line bg-panel-2/60 px-3 py-2.5 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <div className="text-sm font-medium text-paper">默认执行模式</div>
            <div className="mt-0.5 text-[11px] text-mist">
              {form.defaultExecutionMode === 'auto'
                ? 'Auto 模式：写操作免审批自动执行，仍受账号权限控制。'
                : '审批模式：写操作暂停并由人工确认后执行。'}
            </div>
          </div>
          <div className="grid shrink-0 grid-cols-2 rounded-lg border border-line bg-panel p-0.5 text-xs">
            <button
              type="button"
              onClick={() => update('defaultExecutionMode', 'approval')}
              className={cn(
                'inline-flex items-center justify-center gap-1 rounded-md px-2.5 py-1.5 font-medium transition-colors',
                form.defaultExecutionMode === 'approval'
                  ? 'bg-panel-2 text-paper shadow-sm'
                  : 'text-mist hover:text-paper',
              )}
            >
              <ShieldCheck size={12} />
              审批模式
            </button>
            <button
              type="button"
              onClick={() => update('defaultExecutionMode', 'auto')}
              className={cn(
                'inline-flex items-center justify-center gap-1 rounded-md px-2.5 py-1.5 font-medium transition-colors',
                form.defaultExecutionMode === 'auto'
                  ? 'bg-signal/15 text-signal shadow-sm'
                  : 'text-mist hover:text-paper',
              )}
            >
              <Zap size={12} />
              Auto 模式
            </button>
          </div>
        </div>

        <div className="grid gap-3 md:grid-cols-2">
          <Field label="上游账号（含代理网关）">
            <Select
              value={form.accountId}
              onChange={(event) => {
                const accountId = event.target.value
                const account = accounts.find((item) => String(item.id) === accountId)
                setForm((current) => ({
                  ...current,
                  accountId,
                  model: account?.models[0] ?? '',
                }))
              }}
            >
              <option value="">选择账号</option>
              {accounts.map((account) => (
                <option key={account.id} value={account.id}>
                  {account.name}
                  {account.source === 'agent' ? '（代理）' : ''}
                  {account.status !== 'active' ? '（已停用）' : ''}
                </option>
              ))}
            </Select>
          </Field>
          <Field label="默认对话模型">
            <Select
              value={form.model}
              onChange={(event) => update('model', event.target.value)}
              disabled={!form.accountId || !modelOptions.length}
            >
              <option value="">{form.accountId ? '选择模型' : '先选择上游账号'}</option>
              {modelOptions.map((model) => (
                <option key={model} value={model}>
                  {model}
                </option>
              ))}
            </Select>
          </Field>
        </div>

        <div className="space-y-2 rounded-xl border border-line bg-panel-2/40 p-3">
          <div className="text-xs font-semibold text-paper">扩展能力授权</div>
          <div className="flex items-center justify-between gap-3 py-1">
            <div className="min-w-0">
              <div className="text-xs font-medium text-paper">外部 SDK 服务</div>
              <div className="text-[11px] text-mist">允许发现并调用在线外部 SDK 工具。</div>
            </div>
            <Switch checked={form.allowExternalMcp} onCheckedChange={(value) => update('allowExternalMcp', value)} />
          </div>
          <div className="flex items-center justify-between gap-3 border-t border-line/60 py-1 pt-2">
            <div className="min-w-0">
              <div className="text-xs font-medium text-paper">DeepSeek 联网搜索与抓取</div>
              <div className="text-[11px] text-mist">允许联网搜索与读取公网网页正文。</div>
            </div>
            <Switch checked={form.allowDeepseekWeb} onCheckedChange={(value) => update('allowDeepseekWeb', value)} />
          </div>
          <div className="flex items-center justify-between gap-3 border-t border-line/60 py-1 pt-2">
            <div className="min-w-0">
              <div className="text-xs font-medium text-paper">DeepSeek 媒体工具（OCR / ASR / TTS）</div>
              <div className="text-[11px] text-mist">支持附件文档识别、语音转写与合成。</div>
            </div>
            <Switch checked={form.allowDeepseekMedia} onCheckedChange={(value) => update('allowDeepseekMedia', value)} />
          </div>
        </div>

        <div className="space-y-2 rounded-xl border border-line bg-panel-2/40 p-3">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-paper">
              <Terminal size={13} className="text-signal" />
              内置 Docker Linux 沙箱终端
            </div>
            <button
              type="button"
              onClick={() => void sandboxQuery.refetch()}
              disabled={sandboxQuery.isFetching}
              className="inline-flex items-center gap-1 rounded-md border border-line bg-panel px-2 py-1 text-[11px] text-mist transition-colors hover:border-signal/40 hover:text-paper disabled:opacity-50"
            >
              <RefreshCw size={11} className={sandboxQuery.isFetching ? 'animate-spin' : ''} />
              检测状态
            </button>
          </div>
          {sandboxStatus ? (
            !sandboxStatus.configured ? (
              <div className="rounded-lg border border-warn/30 bg-warn/10 px-2.5 py-2 text-[11px] leading-5 text-warn">
                服务端未配置 <code className="font-mono">SANDBOX_DOCKER_URL</code>。在服务器运行{' '}
                <code className="font-mono">docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --build</code>{' '}
                即可自动构建镜像并启用。
              </div>
            ) : sandboxStatus.reachable && sandboxStatus.image_ready !== false ? (
              <div className="flex flex-wrap items-center gap-2 rounded-lg border border-ok/30 bg-ok/10 px-2.5 py-1.5 text-[11px] text-ok">
                <span className="font-medium">Docker 沙箱已就绪</span>
                <span className="text-mist">
                  镜像 <code className="font-mono text-paper">{sandboxStatus.image}</code>
                  {sandboxStatus.docker_version ? ` · Docker ${sandboxStatus.docker_version}` : ''}
                  {` · 运行中 ${sandboxStatus.active_containers}/${sandboxStatus.max_containers}`}
                  {` · ${sandboxStatus.memory_mb}MB / ${sandboxStatus.cpu_cores}C`}
                </span>
              </div>
            ) : (
              <div className="rounded-lg border border-danger/35 bg-danger/10 px-2.5 py-2 text-[11px] leading-5 text-danger">
                {sandboxStatus.error || 'Docker 沙箱当前不可达'}
              </div>
            )
          ) : null}
          <div className="flex items-center justify-between gap-3 py-1">
            <div className="min-w-0">
              <div className="text-xs font-medium text-paper">启用沙箱终端</div>
              <div className="text-[11px] text-mist">
                按会话启动隔离 Linux 容器，执行脚本、音视频与文件加工。
              </div>
            </div>
            <Switch checked={form.allowSandbox} onCheckedChange={(value) => update('allowSandbox', value)} />
          </div>
          {form.allowSandbox ? (
            <>
              <div className="flex items-center justify-between gap-3 border-t border-line/60 py-1 pt-2">
                <div className="min-w-0">
                  <div className="text-xs font-medium text-paper">允许沙箱访问外网</div>
                  <div className="text-[11px] text-mist">
                    默认完全断网隔离，开启后允许外网访问。
                  </div>
                </div>
                <Switch
                  checked={form.sandboxAllowNetwork}
                  onCheckedChange={(value) => update('sandboxAllowNetwork', value)}
                />
              </div>
              <div className="flex items-center justify-between gap-3 border-t border-line/60 py-1 pt-2">
                <div className="min-w-0">
                  <div className="text-xs font-medium text-paper">命令执行前人工审批</div>
                  <div className="text-[11px] text-mist">
                    默认免审批自动执行，开启后每次命令弹出确认。
                  </div>
                </div>
                <Switch
                  checked={form.sandboxRequireApproval}
                  onCheckedChange={(value) => update('sandboxRequireApproval', value)}
                />
              </div>
            </>
          ) : null}
        </div>

        <div className="space-y-2 rounded-xl border border-line bg-panel-2/40 p-3">
          <div className="flex items-center justify-between gap-2">
            <div>
              <div className="text-xs font-semibold text-paper">快捷模型预设</div>
              <div className="text-[11px] text-mist">支持在聊天顶栏一键切换场景模型。</div>
            </div>
            <Button type="button" variant="line" size="sm" disabled={!accounts.length || form.modelPresets.length >= 8} onClick={addPreset}>
              <Plus size={13} /> 添加预设
            </Button>
          </div>
          {form.modelPresets.length ? (
            <div className="grid gap-2 pt-1">
              {form.modelPresets.map((preset, index) => {
                const presetAccount = accounts.find((item) => item.id === preset.account_id)
                return (
                  <div key={preset.id} className="grid grid-cols-1 gap-2 rounded-lg border border-line/70 bg-panel p-2 sm:grid-cols-[110px_1fr_1fr_32px]">
                    <Input
                      value={preset.label}
                      maxLength={40}
                      placeholder="名称"
                      onChange={(event) => updatePreset(index, { label: event.target.value })}
                    />
                    <Select
                      value={String(preset.account_id)}
                      onChange={(event) => {
                        const accId = Number(event.target.value)
                        const acc = accounts.find((item) => item.id === accId)
                        updatePreset(index, { account_id: accId, model: acc?.models[0] ?? '' })
                      }}
                    >
                      {accounts.map((acc) => (
                        <option key={acc.id} value={acc.id}>
                          {acc.name}
                        </option>
                      ))}
                    </Select>
                    <Select
                      value={preset.model}
                      onChange={(event) => updatePreset(index, { model: event.target.value })}
                    >
                      {preset.model && !(presetAccount?.models ?? []).includes(preset.model) ? (
                        <option value={preset.model}>{preset.model}</option>
                      ) : null}
                      {(presetAccount?.models ?? []).map((model) => (
                        <option key={model} value={model}>
                          {model}
                        </option>
                      ))}
                    </Select>
                    <button
                      type="button"
                      aria-label="删除预设"
                      onClick={() => removePreset(index)}
                      className="flex h-9 w-8 items-center justify-center rounded-md text-mist hover:bg-danger/10 hover:text-danger"
                    >
                      <Trash2 size={14} />
                    </button>
                  </div>
                )
              })}
            </div>
          ) : null}
        </div>

        {modelsQuery.isSuccess && !accounts.length ? (
          <div className="rounded-lg border border-warn/30 bg-warn/10 px-3 py-2 text-xs leading-5 text-warn">
            还没有可用的上游账号。先到「上游账号」新增并刷新模型，再回来配置助手。
          </div>
        ) : null}
        {selectedAccount && !selectedAccount.models.length ? (
          <div className="flex items-center gap-2 rounded-lg border border-line bg-elevate px-3 py-2 text-xs text-mist">
            <RefreshCw size={13} />
            这个账号还没有模型目录，请先到上游账号页刷新模型。
          </div>
        ) : null}

        <Field label="系统提示词">
          <textarea
            value={form.systemPrompt}
            onChange={(event) => update('systemPrompt', event.target.value)}
            className="min-h-28 w-full resize-y rounded-md border border-input bg-control px-3 py-2 text-sm leading-6 text-paper outline-none transition-[border-color,box-shadow] placeholder:text-mist-soft focus:border-signal focus:ring-2 focus:ring-signal/20"
            maxLength={8000}
            spellCheck={false}
          />
        </Field>

        <div className="grid gap-3 md:grid-cols-2">
          <Field label={`温度 ${form.temperature.toFixed(1)}`}>
            <input
              type="range"
              min={0}
              max={2}
              step={0.1}
              value={form.temperature}
              onChange={(event) => update('temperature', Number(event.target.value))}
              className="h-9 w-full accent-signal"
            />
          </Field>
          <Field label="最大输出 tokens（0 = 不限制）">
            <Input
              type="number"
              min={0}
              max={1048576}
              value={form.maxTokens}
              onChange={(event) => update('maxTokens', Number(event.target.value) || 0)}
            />
          </Field>
          <Field label="单轮最多工具调用次数">
            <Input
              type="number"
              min={1}
              max={100}
              value={form.maxToolRounds}
              onChange={(event) => update('maxToolRounds', Number(event.target.value) || 20)}
            />
          </Field>
          <Field label="携带最近消息数">
            <Input
              type="number"
              min={4}
              max={2000}
              value={form.historyLimit}
              onChange={(event) => update('historyLimit', Number(event.target.value) || 300)}
            />
          </Field>
        </div>

        <div className="text-[11px] text-mist-soft">
          所有调用均受当前账号权限控制，写操作需人工审批。
        </div>
      </div>
    </Dialog>
  )
}
