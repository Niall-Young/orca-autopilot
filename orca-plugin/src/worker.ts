import { basename, join, resolve } from 'node:path'
import type { OrcaWorkerApi } from 'orca/worker'
import { pick } from './i18n'
import {
  AgentAttentionStabilityTracker,
  buildSystemHealthAlerts,
  classifyAutopilotManagedSession,
  extractTerminalQuestionDetails,
  fetchGithubIssuesWithStatus,
  findAutopilotConfigForRepo,
  hasAutopilotReceipt,
  hasHandoffCreatedIssue,
  inspectLocalBranchSync,
  mergeBoardItems,
  readAutopilotDaemonMetadata,
  readLedgerIssues,
  readLocalDevLock,
  resolveGitRepository,
  resolvePluginRootDir,
  syncBundledSkillsAndCli
} from './board-data'
import type { NeedsYouItem } from './protocol'

const POLL_INTERVAL_MS = 15_000

function shellQuote(arg: string): string {
  return `'${arg.replace(/'/g, `'\\''`)}'`
}

function psQuote(arg: string): string {
  return `'${arg.replace(/'/g, `''`)}'`
}

function buildOpenTuiShellCommand(tuiScriptPath: string, repoPath: string): string {
  if (process.platform === 'win32') {
    return `if (Get-Command bun -ErrorAction SilentlyContinue) { & bun ${psQuote(tuiScriptPath)} ${psQuote(repoPath)} } else { & node ${psQuote(tuiScriptPath)} ${psQuote(repoPath)} }`
  }
  return `if command -v bun >/dev/null 2>&1; then exec bun ${shellQuote(tuiScriptPath)} ${shellQuote(repoPath)}; else exec node ${shellQuote(tuiScriptPath)} ${shellQuote(repoPath)}; fi`
}

export default function activate(orca: OrcaWorkerApi) {
  const pluginRoot = resolvePluginRootDir()
  const tuiScriptPath = join(pluginRoot, 'src', 'tui', 'app.ts')
  try {
    syncBundledSkillsAndCli(resolve(pluginRoot, '..'))
  } catch (err) {
    orca.log(`bundled skills/cli sync skipped: ${String(err)}`)
  }
  const notifiedIds = new Set<string>()
  const activeBoardTerminals = new Map<string, string>()
  const attentionTracker = new AgentAttentionStabilityTracker()
  let pollTimer: ReturnType<typeof setInterval> | null = null
  let debounceTimer: ReturnType<typeof setTimeout> | null = null

  async function resolveActiveWorkspace() {
    let workspaceId: string | undefined
    let repoPath: string | null = null
    let projectId: string | null = null

    try {
      const ctx = await orca.host.call('workspace.readContext')
      if (ctx?.workspaceId) workspaceId = ctx.workspaceId
    } catch {
      // ignore
    }

    try {
      const wsList = await orca.host.call('workspace.list', { includeStatus: true })
      const workspaces = wsList.workspaces || []
      const match =
        (workspaceId ? workspaces.find((w) => w.id === workspaceId) : null) || workspaces[0]
      if (match) {
        workspaceId = match.id
        projectId = match.projectId ?? null
        repoPath = resolve(match.path)
      }
      return { workspaceId, repoPath, projectId, workspaces }
    } catch {
      return { workspaceId, repoPath, projectId, workspaces: [] }
    }
  }

  async function countNeedsYou(): Promise<{
    projectName: string
    needsYou: NeedsYouItem[]
    nextDebounceMs: number | null
  } | null> {
    const { repoPath, projectId, workspaces } = await resolveActiveWorkspace()
    if (!repoPath) return null

    const nowMs = Date.now()
    const gitInfo = await resolveGitRepository(repoPath)
    const rootPath = gitInfo.rootPath
    const autopilot = findAutopilotConfigForRepo(rootPath, gitInfo.repository)

    const related = workspaces.filter((w) => {
      if (projectId && w.projectId === projectId) return true
      if (resolve(w.path) === rootPath) return true
      return false
    })

    const [ledgerRows, ghResult, rawBranchSync, daemonMeta] = await Promise.all([
      autopilot ? readLedgerIssues(autopilot.dbPath) : Promise.resolve([]),
      fetchGithubIssuesWithStatus(rootPath),
      inspectLocalBranchSync(rootPath),
      autopilot
        ? readAutopilotDaemonMetadata(autopilot.dbPath, autopilot.repository || gitInfo.repository)
        : Promise.resolve({ branchSync: null, autoStash: null, batchCircuitBreaker: null })
    ])
    const branchSync = rawBranchSync
      ? { ...rawBranchSync, daemonState: daemonMeta.branchSync }
      : daemonMeta.branchSync &&
          (daemonMeta.branchSync.status === 'resolving' ||
            daemonMeta.branchSync.status === 'sync-pr-open' ||
            daemonMeta.branchSync.status === 'push-failed')
        ? {
            branch: daemonMeta.branchSync.branch || 'main',
            ahead: daemonMeta.branchSync.ahead ?? 0,
            behind: daemonMeta.branchSync.behind ?? 0,
            hasConflict: false,
            dirty: false,
            daemonState: daemonMeta.branchSync
          }
        : null
    const githubIssues = ghResult.issues
    const activeRepairRows = ledgerRows.filter(
      (r) => r.status === 'running' || r.status === 'claimed' || r.attempt_status === 'running'
    )
    const localLock = readLocalDevLock(rootPath)

    const agentQuestions: NeedsYouItem[] = []
    const managedSessionKeys = new Set<string>()
    let nextDebounceMs: number | null = null

    for (const ws of related) {
      try {
        const res = await orca.host.call('agents.list', { workspaceId: ws.id })
        for (const agent of res.agents || []) {
          if (!agent.terminalId) continue
          const agentState = String(agent.state || '')
          const agentTitle = agent.task?.title || agent.title || ''
          const ownership = classifyAutopilotManagedSession({
            agent: {
              terminalId: agent.terminalId,
              agent: agent.agent,
              title: agentTitle,
              worktreeId: ws.id,
              worktreePath: ws.path,
              updatedAt: agent.stateStartedAt
            },
            repoPath: rootPath,
            activeRepairRows,
            localLock
          })
          if (!ownership) continue

          managedSessionKeys.add(agent.terminalId)
          const stability = attentionTracker.evaluate({
            sessionKey: agent.terminalId,
            state: agentState,
            stateSinceMs: agent.stateStartedAt,
            nowMs
          })
          if (!stability.stable) {
            if (stability.remainingMs > 0) {
              nextDebounceMs =
                nextDebounceMs === null
                  ? stability.remainingMs
                  : Math.min(nextDebounceMs, stability.remainingMs)
            }
            continue
          }

          const isExplicitWait =
            agentState === 'blocked' || agentState === 'waiting' || agentState === 'permission'
          const isDoneOrIdle = agentState === 'done' || agentState === 'idle'
          if (!isExplicitWait && !isDoneOrIdle) continue

          let output = ''
          try {
            const readRes = await orca.host.call('terminal.read', {
              terminalId: agent.terminalId,
              maxLines: 40
            })
            output = (readRes.lines || []).join('\n')
          } catch {
            output = ''
          }

          if (
            ownership.kind === 'handoff' &&
            isDoneOrIdle &&
            hasHandoffCreatedIssue({
              output,
              repository: autopilot?.repository || gitInfo.repository,
              githubIssues,
              agentUpdatedMs: agent.stateStartedAt || nowMs
            })
          ) {
            continue
          }

          if (ownership.kind === 'repair' && isDoneOrIdle && hasAutopilotReceipt(output)) {
            continue
          }

          const extracted = extractTerminalQuestionDetails(output)
          agentQuestions.push({
            id: `agent-${agent.terminalId}`,
            kind: 'agent-question',
            title:
              ownership.kind === 'repair'
                ? `#${ownership.row.issue_number} ${ownership.row.title}`
                : ownership.kind === 'local' && ownership.lock
                  ? ownership.lock.title
                  : agentTitle ||
                      pick({
                        es: `El agente en ${ws.name} necesita tu confirmación`,
                        en: `Agent in ${ws.name} needs your confirmation`,
                        zh: `${ws.name} 中的助手需要你确认`
                      }),
            question: extracted.question,
            ...(extracted.choiceMenu ? { choiceMenu: extracted.choiceMenu } : {}),
            terminalId: agent.terminalId,
            workspaceId: ws.id,
            agentName: agent.agent || 'Agent',
            state:
              agentState === 'blocked'
                ? 'blocked'
                : agentState === 'permission'
                  ? 'permission'
                  : 'waiting',
            updatedAt: new Date(agent.stateStartedAt || nowMs).toISOString()
          })
        }
      } catch {
        continue
      }
    }

    attentionTracker.prune(managedSessionKeys)

    const systemAlerts = buildSystemHealthAlerts({
      repository: autopilot?.repository || gitInfo.repository,
      autopilotInstalled: Boolean(autopilot),
      autopilotLabel: autopilot?.label,
      pollIntervalSeconds: autopilot?.pollIntervalSeconds,
      maxConcurrentWorkers: autopilot?.maxConcurrentWorkers,
      githubError: ghResult.error,
      branchSync,
      autoStash: daemonMeta.autoStash,
      batchCircuitBreaker: daemonMeta.batchCircuitBreaker,
      ledgerRows,
      githubIssues
    })

    const merged = mergeBoardItems({
      ledgerRows,
      githubIssues,
      agentQuestions,
      systemAlerts,
      publication: autopilot?.publication ?? null
    })
    return {
      projectName: basename(rootPath),
      needsYou: merged.needsYou,
      nextDebounceMs
    }
  }

  async function refreshStatusBarAndNotify() {
    try {
      const summary = await countNeedsYou()
      if (!summary) return
      if (debounceTimer) {
        clearTimeout(debounceTimer)
        debounceTimer = null
      }
      if (summary.nextDebounceMs !== null) {
        debounceTimer = setTimeout(() => {
          debounceTimer = null
          void refreshStatusBarAndNotify()
        }, summary.nextDebounceMs + 250)
      }
      const count = summary.needsYou.length
      await orca.host.call('statusBar.update', {
        id: 'autopilot-status',
        text:
          count > 0
            ? pick({
                es: `Autopilot · ${count} pend.`,
                en: `Autopilot · ${count} pending`,
                zh: `Autopilot · ${count} 待处理`
              })
            : 'Autopilot',
        tone: count > 0 ? 'warning' : 'neutral',
        tooltip:
          count > 0
            ? pick({
                es: `${summary.projectName}: ${count} pendiente(s) requieren respuesta o confirmación (clic para abrir Autopilot)`,
                en: `${summary.projectName}: ${count} item(s) need your reply or confirmation (click to open Autopilot)`,
                zh: `${summary.projectName} 有 ${count} 件事需要你回复或确认（点击打开 Orca Autopilot）`
              })
            : pick({
                es: `Abrir consola Orca Autopilot de ${summary.projectName} (TUI)`,
                en: `Open ${summary.projectName} Orca Autopilot console (TUI)`,
                zh: `在终端打开 ${summary.projectName} 的 Orca Autopilot 控制台 (TUI)`
              })
      })

      for (const item of summary.needsYou) {
        if (!notifiedIds.has(item.id)) {
          notifiedIds.add(item.id)
          void orca.host.call('notifications.show', {
            title: pick({
              es: `${summary.projectName} requiere tu confirmación`,
              en: `${summary.projectName} needs your confirmation`,
              zh: `${summary.projectName} 需要你确认`
            }),
            body: item.title
          })
        }
      }
    } catch (err) {
      orca.log(`status bar refresh failed: ${String(err)}`)
    }
  }

  async function openTerminalBoard() {
    const { workspaceId, repoPath } = await resolveActiveWorkspace()
    if (!workspaceId || !repoPath) {
      void orca.host.call('notifications.show', {
        title: pick({
          es: 'No se pudo abrir Orca Autopilot',
          en: 'Cannot open Orca Autopilot',
          zh: '无法打开 Orca Autopilot'
        }),
        body: pick({
          es: 'Seleccioná primero un proyecto o worktree en la barra lateral de Orca.',
          en: 'Please select a project workspace in the Orca sidebar first.',
          zh: '请先在 Orca 左侧选择一个项目工作区。'
        })
      })
      return pick({
        es: 'No se detectó ningún proyecto activo',
        en: 'No active project workspace detected',
        zh: '未检测到当前项目工作区'
      })
    }

    const existingTerminalId = activeBoardTerminals.get(workspaceId)
    if (existingTerminalId) {
      try {
        const focused = await orca.host.call('terminal.focus', { terminalId: existingTerminalId })
        if (focused.focused) {
          return pick({
            es: `Cambiado a la consola Autopilot de ${basename(repoPath)}`,
            en: `Switched to ${basename(repoPath)} Orca Autopilot console`,
            zh: `已切换到 ${basename(repoPath)} 的 Orca Autopilot 终端控制台`
          })
        }
      } catch {
        activeBoardTerminals.delete(workspaceId)
      }
    }

    const command = buildOpenTuiShellCommand(tuiScriptPath, repoPath)
    const created = await orca.host.call('terminal.create', {
      workspaceId,
      title: 'Autopilot',
      command
    })
    activeBoardTerminals.set(workspaceId, created.terminalId)
    try {
      await orca.host.call('terminal.focus', { terminalId: created.terminalId })
    } catch {
      // ignore focus failure on headless host
    }
    return pick({
      es: `Consola Orca Autopilot abierta para ${basename(repoPath)}`,
      en: `Opened ${basename(repoPath)} Orca Autopilot console`,
      zh: `已在终端打开 ${basename(repoPath)} 的 Orca Autopilot 控制台`
    })
  }

  orca.commands.register('open-autopilot', async () => {
    return await openTerminalBoard()
  })

  orca.events.on('agent.status.changed', () => {
    void refreshStatusBarAndNotify()
  })

  orca.events.on('workspace.changed', () => {
    void refreshStatusBarAndNotify()
  })

  void refreshStatusBarAndNotify()
  pollTimer = setInterval(() => {
    void refreshStatusBarAndNotify()
  }, POLL_INTERVAL_MS)

  return () => {
    if (pollTimer) clearInterval(pollTimer)
    if (debounceTimer) clearTimeout(debounceTimer)
  }
}
