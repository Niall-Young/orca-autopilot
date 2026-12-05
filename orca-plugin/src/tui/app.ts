#!/usr/bin/env bun
// Interactive Claude Code-style Terminal TUI for GitHub Issue Workflow.
// Features an always-ready bottom composer, slash command palette (/bug, /direct,
// /agent, /refresh, /quit, etc.), mouse clicks, scroll wheel, bracketed paste,
// and macOS clipboard screenshot paste (^V).

import { basename, resolve } from 'node:path'
import { AgentAttentionStabilityTracker } from '../board-data'
import { getLocale, normalizeLocaleTag, pick, saveLocalePreference, type Locale } from '../i18n'
import type { IssueKind, NeedsYouItem, SavedAttachment, SubmitMode } from '../protocol'
import {
  appendInlineAttachment,
  backspaceWithInlineAttachments,
  removeInlineAttachmentById,
  stripInlineAttachmentTokens
} from './attachments'
import {
  filterSlashCommands,
  isSlashMenuOpen,
  parseSlashCommand,
  splitComposerText,
  type SlashCommandId
} from './commands'
import { InputParser, type InputEvent } from './input'
import {
  attachLocalFilePaths,
  captureClipboardAttachments,
  formatDefaultTerminalTitle,
  formatOscTitleSequence,
  loadBoardSnapshot,
  openUrlInBrowser,
  replyToAgentTerminal,
  runIssueAdminAction,
  sanitizeTerminalTitle,
  saveAgentConfig,
  selectAgentTerminalChoice,
  setOrcaTerminalTitle,
  stopAutopilot,
  submitIssueFromTui,
  syncDivergedBranchFromTui,
  type PendingHandoff
} from './orca-cli'
import {
  buildMainRows,
  COMPOSER_HEIGHT,
  DEFAULT_SUBMIT_MODE,
  nextIssueKind,
  nextSubmitMode,
  renderTui,
  resolveSelectedMainRowAction,
  type TuiState
} from './render'
import { ANSI, type CursorPosition, type ScreenBuffer } from './screen'

const POLL_INTERVAL_MS = 12_000

export type IssueBoardTuiOptions = {
  openUrl?: (url: string) => Promise<void> | void
  writeOutput?: (chunk: string) => void
  title?: string
  setTerminalTitle?: (title: string) => Promise<boolean> | boolean
  replyAgent?: typeof replyToAgentTerminal
  selectAgentChoice?: typeof selectAgentTerminalChoice
}

export function parseTuiCliArgs(
  argv: readonly string[],
  fallbackCwd = process.cwd()
): { targetPath: string; title?: string } {
  let targetPath: string | undefined
  let title: string | undefined
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg === '--title') {
      const next = argv[i + 1]
      if (next !== undefined) {
        title = next
        i += 1
      }
      continue
    }
    if (arg.startsWith('--title=')) {
      title = arg.slice('--title='.length)
      continue
    }
    if (!arg.startsWith('-') && !targetPath) {
      targetPath = arg
    }
  }
  const cleanTitle = title !== undefined ? sanitizeTerminalTitle(title) : ''
  return {
    targetPath: targetPath || fallbackCwd,
    ...(cleanTitle ? { title: cleanTitle } : {})
  }
}

export class IssueBoardTui {
  private readonly targetPath: string
  private readonly openUrl: (url: string) => Promise<void> | void
  private readonly writeOutput: (chunk: string) => void
  private readonly setTerminalTitle: (title: string) => Promise<boolean> | boolean
  private readonly replyAgent: typeof replyToAgentTerminal
  private readonly selectAgentChoice: typeof selectAgentTerminalChoice
  private customTitle: string | null
  private currentTerminalTitle = ''
  private readonly pendingHandoffs = new Map<string, PendingHandoff>()
  private readonly dismissedAlertIds = new Set<string>()
  private readonly attentionTracker = new AgentAttentionStabilityTracker()
  private readonly parser = new InputParser()
  private state: TuiState
  private lastBuffer: ScreenBuffer | null = null
  private lastRenderedLines: string[] | null = null
  private lastCursor: CursorPosition | null = null
  private lastWidth = 0
  private lastHeight = 0
  private pollTimer: ReturnType<typeof setInterval> | null = null
  private errorTimer: ReturnType<typeof setTimeout> | null = null
  private cleanedUp = false

  constructor(targetPath: string, options?: IssueBoardTuiOptions) {
    this.targetPath = resolve(targetPath)
    this.openUrl = options?.openUrl ?? openUrlInBrowser
    this.writeOutput = options?.writeOutput ?? ((chunk: string) => {
      process.stdout.write(chunk)
    })
    this.replyAgent = options?.replyAgent ?? replyToAgentTerminal
    this.selectAgentChoice = options?.selectAgentChoice ?? selectAgentTerminalChoice
    this.setTerminalTitle = options?.setTerminalTitle ?? ((title: string) => setOrcaTerminalTitle(title))
    const initialCustom = options?.title ? sanitizeTerminalTitle(options.title) : ''
    this.customTitle = initialCustom || null
    this.state = {
      snapshot: null,
      loading: true,
      activeTab: 'issues',
      activePane: 'main',
      selectedIndex: 1,
      scrollOffset: 0,
      attentionIndex: 0,
      attentionScroll: 0,
      busyIds: new Set(),
      composer: {
        text: '',
        mode: DEFAULT_SUBMIT_MODE,
        kind: 'feature',
        followUpOf: null,
        attachments: [],
        submitting: false,
        slashIndex: 0
      },
      modal: { type: 'none' },
      errorNotice: null
    }
  }

  start() {
    if (!process.stdin.isTTY || !process.stdout.isTTY) {
      console.error(
        pick({
          es: 'orca-autopilot requiere ejecutarse en una terminal interactiva (TTY).',
          en: 'orca-autopilot requires an interactive terminal (TTY).',
          zh: 'orca-autopilot 需要在交互式终端（TTY）中运行。'
        })
      )
      process.exit(1)
    }

    process.stdin.setRawMode(true)
    process.stdin.resume()
    process.stdin.setEncoding('utf8')

    this.writeOutput(
      ANSI.altScreenOn +
        ANSI.autoWrapOff +
        ANSI.cursorHide +
        ANSI.mouseOn +
        ANSI.bracketedPasteOn
    )

    void this.applyTerminalTitle(this.resolveDesiredTerminalTitle())

    process.stdin.on('data', this.onStdinData)
    process.stdout.on('resize', this.onResize)
    process.on('SIGINT', this.onSignal)
    process.on('SIGTERM', this.onSignal)

    this.render(true)
    void this.refresh()
    this.pollTimer = setInterval(() => {
      void this.refresh(true)
    }, POLL_INTERVAL_MS)
  }

  private onSignal = () => {
    this.quit(0)
  }

  private onResize = () => {
    this.lastRenderedLines = null
    this.lastCursor = null
    this.render(true)
  }

  private onStdinData = (chunk: string) => {
    const events = this.parser.feed(chunk)
    for (const ev of events) {
      this.handleEvent(ev)
    }
  }

  private quit(code = 0) {
    if (this.cleanedUp) return
    this.cleanedUp = true
    if (this.pollTimer) clearInterval(this.pollTimer)
    if (this.errorTimer) clearTimeout(this.errorTimer)
    process.stdin.off('data', this.onStdinData)
    process.stdout.off('resize', this.onResize)
    try {
      if (process.stdin.isTTY) process.stdin.setRawMode(false)
      process.stdin.pause()
    } catch {
      // ignore
    }
    this.writeOutput(
      formatOscTitleSequence('') +
        ANSI.bracketedPasteOff +
        ANSI.mouseOff +
        ANSI.autoWrapOn +
        ANSI.cursorShow +
        ANSI.altScreenOff +
        ANSI.reset
    )
    process.exit(code)
  }

  private resolveDesiredTerminalTitle(): string {
    if (this.customTitle) return this.customTitle
    return formatDefaultTerminalTitle(this.state.snapshot?.projectName || basename(this.targetPath))
  }

  private async applyTerminalTitle(title: string, force = false): Promise<boolean> {
    const clean = sanitizeTerminalTitle(title)
    if (!clean) return false
    if (!force && clean === this.currentTerminalTitle) return true
    this.currentTerminalTitle = clean
    this.writeOutput(formatOscTitleSequence(clean))
    try {
      return Boolean(await this.setTerminalTitle(clean))
    } catch {
      return false
    }
  }

  private async handleRenameTerminal(arg: string) {
    const trimmed = arg.trim()
    const lower = trimmed.toLowerCase()
    if (!trimmed || ['default', 'reset', '默认', '恢复'].includes(lower)) {
      this.customTitle = null
    } else {
      const clean = sanitizeTerminalTitle(trimmed)
      if (!clean) {
        this.showError(
          pick({
            es: 'El nombre de la pestaña no puede estar vacío',
            en: 'Terminal title cannot be empty',
            zh: '终端名称不能为空'
          })
        )
        return
      }
      this.customTitle = clean
    }
    const desired = this.resolveDesiredTerminalTitle()
    await this.applyTerminalTitle(desired, true)
    this.render()
  }

  private showError(text: string) {
    this.state.errorNotice = text
    this.render()
    if (this.errorTimer) clearTimeout(this.errorTimer)
    this.errorTimer = setTimeout(() => {
      this.state.errorNotice = null
      this.render()
    }, 3500)
    this.errorTimer.unref?.()
  }

  private clearError() {
    if (!this.state.errorNotice) return
    this.state.errorNotice = null
    if (this.errorTimer) {
      clearTimeout(this.errorTimer)
      this.errorTimer = null
    }
  }

  private cycleIssueKind() {
    if (this.state.composer.mode === 'local') return
    this.state.composer.kind = nextIssueKind(this.state.composer.kind)
    this.render()
  }

  private cycleSubmitMode() {
    this.state.composer.mode = nextSubmitMode(this.state.composer.mode)
    this.render()
  }

  private render(forceClear = false) {
    const width = process.stdout.columns || 100
    const height = process.stdout.rows || 30
    const sizeChanged = this.lastWidth !== width || this.lastHeight !== height
    const shouldClear = forceClear || sizeChanged
    this.lastWidth = width
    this.lastHeight = height

    const buf = renderTui(this.state, width, height)
    this.lastBuffer = buf
    if (shouldClear) {
      this.lastRenderedLines = null
      this.lastCursor = null
    }
    const { output, lines, cursor } = buf.diffOutput(this.lastRenderedLines, this.lastCursor)
    this.lastRenderedLines = lines
    this.lastCursor = cursor
    const frame = (shouldClear ? ANSI.cursorHide + ANSI.clearScreen : '') + output
    if (frame) {
      this.writeOutput(ANSI.syncStart + frame + ANSI.syncEnd)
    }
  }

  private async refresh(silent = false) {
    if (!silent) {
      this.state.loading = true
      this.render()
    }
    try {
      const snap = await loadBoardSnapshot(this.targetPath, this.pendingHandoffs, undefined, {
        dismissedAlertIds: this.dismissedAlertIds,
        attentionTracker: this.attentionTracker
      })
      this.state.snapshot = snap
      this.state.loading = false
      if (!this.customTitle) {
        void this.applyTerminalTitle(this.resolveDesiredTerminalTitle())
      }
      this.normalizeSelection()
      this.render()
    } catch {
      this.state.loading = false
      this.render()
    }
  }

  private normalizeSelection() {
    const rows = buildMainRows(this.state.snapshot, this.state.activeTab)
    if (rows.length === 0) {
      this.state.selectedIndex = 0
      this.state.scrollOffset = 0
      return
    }
    if (
      this.state.selectedIndex < 0 ||
      this.state.selectedIndex >= rows.length ||
      rows[this.state.selectedIndex].kind === 'section'
    ) {
      const firstSelectable = rows.findIndex((r) => r.kind !== 'section')
      this.state.selectedIndex = firstSelectable >= 0 ? firstSelectable : 0
    }
  }

  private moveSelection(delta: number) {
    if (this.state.activePane === 'attention') {
      const len = this.state.snapshot?.needsYou.length ?? 0
      if (len === 0) return
      this.state.attentionIndex = Math.max(0, Math.min(len - 1, this.state.attentionIndex + delta))
      this.state.attentionScroll = Math.min(this.state.attentionScroll, this.state.attentionIndex)
      this.render()
      return
    }

    const rows = buildMainRows(this.state.snapshot, this.state.activeTab)
    if (rows.length === 0) return
    let next = this.state.selectedIndex + delta
    while (next >= 0 && next < rows.length && rows[next].kind === 'section') {
      next += delta > 0 ? 1 : -1
    }
    if (next >= 0 && next < rows.length) {
      this.state.selectedIndex = next
      const height = process.stdout.rows || 30
      const listH = Math.max(1, height - COMPOSER_HEIGHT - 5)
      if (next < this.state.scrollOffset) {
        this.state.scrollOffset = Math.max(0, next - 1)
      } else if (next >= this.state.scrollOffset + listH) {
        this.state.scrollOffset = next - listH + 1
      }
      this.render()
    }
  }

  private openCurrentMainRow() {
    const result = resolveSelectedMainRowAction(this.state)
    if (result.kind === 'open') {
      this.dispatchAction('open-url', result.url)
    } else if (result.kind === 'no-url') {
      this.showError(
        pick({
          es: 'Este elemento todavía no tiene enlace de GitHub',
          en: 'This item does not have a GitHub URL yet',
          zh: '该条目尚未生成 GitHub 链接'
        })
      )
    }
  }

  private openSettingsModal() {
    const snap = this.state.snapshot
    const def = snap?.defaultAgent || snap?.preferredAgent || 'codex'
    const allowed =
      snap && snap.allowedAgents.length > 0 ? Array.from(new Set([def, ...snap.allowedAgents])) : [def]
    const handoff = snap?.handoffAgent?.trim() || null
    this.state.modal = {
      type: 'settings',
      section: 'worktree',
      defaultAgent: def,
      allowedAgents: allowed,
      handoffAgent: handoff,
      cursor: 0,
      saving: false
    }
    const ids = this.getSettingsAgentIds()
    const defIdx = ids.indexOf(def)
    if (defIdx >= 0) {
      this.state.modal.cursor = defIdx
    }
    this.render()
  }

  private getSettingsAgentIds(): string[] {
    const modal = this.state.modal
    if (modal.type !== 'settings') return []
    const installed = this.state.snapshot?.installedAgents ?? []
    return Array.from(
      new Set([
        ...installed.map((a) => a.id),
        ...(modal.defaultAgent ? [modal.defaultAgent] : []),
        ...modal.allowedAgents,
        ...(modal.handoffAgent ? [modal.handoffAgent] : [])
      ])
    )
  }

  private switchSettingsSection(section: 'worktree' | 'handoff') {
    const modal = this.state.modal
    if (modal.type !== 'settings') return
    const ids = this.getSettingsAgentIds()
    modal.section = section
    if (section === 'worktree') {
      const idx = ids.indexOf(modal.defaultAgent)
      modal.cursor = idx >= 0 ? idx : 0
    } else {
      const idx = modal.handoffAgent ? ids.indexOf(modal.handoffAgent) : -1
      modal.cursor = idx >= 0 ? idx + 1 : 0
    }
    this.render()
  }

  private executeSlashCommand(id: SlashCommandId, arg: string) {
    const c = this.state.composer
    const existingTokens = c.attachments.map((a) => a.token).join(' ')
    c.slashIndex = 0

    switch (id) {
      case 'bug':
      case 'feature':
      case 'polish': {
        c.kind = id as IssueKind
        if (c.mode === 'local') {
          c.mode = DEFAULT_SUBMIT_MODE
        }
        const cleanedArg = stripInlineAttachmentTokens(arg, c.attachments).trim()
        if (cleanedArg) {
          c.text = arg
          void this.handleComposerSubmit(arg)
        } else {
          c.text = arg.trim() || existingTokens
          this.render()
        }
        return
      }
      case 'handoff':
      case 'direct':
      case 'local': {
        c.mode = id as SubmitMode
        const cleanedArg = stripInlineAttachmentTokens(arg, c.attachments).trim()
        if (cleanedArg) {
          c.text = arg
          void this.handleComposerSubmit(arg)
        } else {
          c.text = arg.trim() || existingTokens
          this.render()
        }
        return
      }
      case 'lite': {
        c.text = existingTokens
        void this.handleToggleWorkerMode(arg)
        return
      }
      case 'agent':
        c.text = existingTokens
        this.openSettingsModal()
        return
      case 'refresh':
        c.text = existingTokens
        void this.refresh()
        return
      case 'issues':
        c.text = existingTokens
        this.dispatchAction('switch-tab', 'issues')
        return
      case 'prs':
        c.text = existingTokens
        this.dispatchAction('switch-tab', 'prs')
        return
      case 'autopilot': {
        c.text = existingTokens
        const lower = arg.trim().toLowerCase()
        if (['off', 'stop', 'pause', 'disable', '关闭', '暂停'].includes(lower)) {
          void this.handleStopAutopilot()
        } else if (['on', 'start', 'resume', 'enable', '开启', '恢复'].includes(lower)) {
          void this.handleEnableAutopilot()
        } else if (this.state.snapshot?.autopilotInstalled && this.state.snapshot?.autopilotRunning) {
          void this.handleStopAutopilot()
        } else {
          void this.handleEnableAutopilot()
        }
        return
      }
      case 'stop':
        c.text = existingTokens
        void this.handleStopAutopilot()
        return
      case 'paste':
        c.text = existingTokens
        void this.handlePasteClipboardImage()
        return
      case 'title':
        c.text = existingTokens
        void this.handleRenameTerminal(arg)
        return
      case 'lang': {
        c.text = existingTokens
        const trimmedArg = arg.trim()
        const order: readonly Locale[] = ['zh', 'en', 'es']
        const requested = normalizeLocaleTag(trimmedArg)
        if (trimmedArg && !requested) {
          this.showError(
            pick({
              es: `Idioma no soportado: ${trimmedArg} (disponibles: zh / en / es)`,
              en: `Unsupported language: ${trimmedArg} (supported: zh / en / es)`,
              zh: `不支持的语言：${trimmedArg}（可选：zh / en / es）`
            })
          )
          return
        }
        const nextLang =
          requested ?? order[(order.indexOf(getLocale()) + 1) % order.length]
        saveLocalePreference(nextLang)
        void this.refresh()
        return
      }
      case 'clear':
        c.text = ''
        c.attachments = []
        c.followUpOf = null
        this.render()
        return
      case 'quit':
        c.text = ''
        this.quit(0)
        return
    }
  }

  private dispatchAction(action: string, payload?: unknown) {
    switch (action) {
      case 'noop':
      case 'focus-composer':
        return
      case 'quit':
        this.quit(0)
        return
      case 'refresh':
        void this.refresh()
        return
      case 'close-modal':
        this.state.modal = { type: 'none' }
        this.render()
        return
      case 'switch-tab': {
        const nextTab = payload as 'issues' | 'prs'
        this.state.activeTab = nextTab
        this.state.activePane = 'main'
        this.state.selectedIndex = 1
        this.state.scrollOffset = 0
        this.normalizeSelection()
        this.render()
        return
      }
      case 'focus-pane':
        this.state.activePane = payload === 'attention' ? 'attention' : 'main'
        this.render()
        return
      case 'select-main-row': {
        const idx = Number(payload)
        const alreadySelected =
          this.state.activePane === 'main' && this.state.selectedIndex === idx
        this.state.activePane = 'main'
        this.state.selectedIndex = idx
        if (alreadySelected) {
          this.openCurrentMainRow()
        } else {
          this.render()
        }
        return
      }
      case 'select-attention':
        this.state.activePane = 'attention'
        this.state.attentionIndex = Number(payload)
        this.render()
        return
      case 'cycle-issue-kind':
        this.cycleIssueKind()
        return
      case 'cycle-submit-mode':
        this.cycleSubmitMode()
        return
      case 'open-followup': {
        const num = Number(payload) || null
        this.state.modal = { type: 'none' }
        this.state.composer.followUpOf = num
        this.render()
        return
      }
      case 'exec-slash':
        this.executeSlashCommand(payload as SlashCommandId, '')
        return
      case 'open-settings':
        this.openSettingsModal()
        return
      case 'enable-autopilot':
        void this.handleEnableAutopilot()
        return
      case 'stop-autopilot':
        void this.handleStopAutopilot()
        return
      case 'open-url':
        if (typeof payload === 'string' && payload.trim()) {
          void this.openUrl(payload.trim())
        }
        return
      case 'approve-agent': {
        const item = payload as Extract<NeedsYouItem, { kind: 'agent-question' }>
        void this.handleApproveAgent(item)
        return
      }
      case 'open-reply': {
        const item = payload as Extract<NeedsYouItem, { kind: 'agent-question' }>
        const menu = item.choiceMenu
        const initialChoiceIdx =
          menu && menu.options.length > 0
            ? Math.max(0, Math.min(menu.activeIndex, menu.options.length - 1))
            : 0
        const initialFocus: 'choices' | 'input' =
          menu && menu.options.length > 0 && !menu.options[initialChoiceIdx]?.isCustomInput
            ? 'choices'
            : 'input'
        this.state.modal = {
          type: 'reply',
          item,
          text: '',
          attachments: [],
          sending: false,
          selectedChoiceIndex: initialChoiceIdx,
          focusArea: initialFocus,
          choiceScroll: 0
        }
        this.render()
        return
      }
      case 'issue-retry': {
        const item = payload as Extract<NeedsYouItem, { kind: 'issue-attention' }>
        void this.handleIssueAction(item, 'retry')
        return
      }
      case 'issue-discard': {
        const item = payload as Extract<NeedsYouItem, { kind: 'issue-attention' }>
        void this.handleIssueAction(item, 'discard')
        return
      }
      case 'dismiss-alert': {
        const alertId = String(payload || '')
        if (!alertId) return
        this.dismissedAlertIds.add(alertId)
        if (alertId.startsWith('handoff-exited-')) {
          this.pendingHandoffs.delete(alertId.slice('handoff-exited-'.length))
        } else if (alertId.startsWith('local-exited-')) {
          this.pendingHandoffs.delete(alertId.slice('local-exited-'.length))
        }
        if (this.state.snapshot) {
          this.state.snapshot = {
            ...this.state.snapshot,
            needsYou: this.state.snapshot.needsYou.filter((i) => i.id !== alertId)
          }
          this.normalizeSelection()
        }
        this.render()
        return
      }
      case 'retry-handoff-alert': {
        const item = payload as Extract<NeedsYouItem, { kind: 'system-alert' }>
        if (item.id.startsWith('handoff-exited-')) {
          this.pendingHandoffs.delete(item.id.slice('handoff-exited-'.length))
        } else if (item.id.startsWith('local-exited-')) {
          this.pendingHandoffs.delete(item.id.slice('local-exited-'.length))
        }
        if (item.retryTitle) {
          this.state.composer.text = item.retryTitle
          this.state.composer.mode = item.retryMode || 'handoff'
          this.state.composer.slashIndex = 0
        }
        if (this.state.snapshot) {
          this.state.snapshot = {
            ...this.state.snapshot,
            needsYou: this.state.snapshot.needsYou.filter((i) => i.id !== item.id)
          }
          this.normalizeSelection()
        }
        this.render()
        return
      }
      case 'sync-diverged-branch': {
        const item = payload as Extract<NeedsYouItem, { kind: 'system-alert' }>
        void this.handleSyncDivergedBranch(item)
        return
      }
      case 'reply-paste-image':
        void this.handlePasteClipboardImage()
        return
      case 'remove-composer-attachment': {
        const id = Number(payload)
        const c = this.state.composer
        const next = removeInlineAttachmentById(c.text, c.attachments, id)
        c.text = next.text
        c.attachments = next.attachments
        c.slashIndex = 0
        this.render()
        return
      }
      case 'remove-reply-attachment': {
        if (this.state.modal.type !== 'reply') return
        const id = Number(payload)
        const next = removeInlineAttachmentById(this.state.modal.text, this.state.modal.attachments, id)
        this.state.modal.text = next.text
        this.state.modal.attachments = next.attachments
        this.render()
        return
      }
      case 'reply-select-choice': {
        if (this.state.modal.type !== 'reply' || this.state.modal.sending) return
        const menu = this.state.modal.item.choiceMenu
        const idx = Number(payload)
        if (!menu || !Number.isInteger(idx) || idx < 0 || idx >= menu.options.length) return
        this.state.modal.selectedChoiceIndex = idx
        const opt = menu.options[idx]
        if (opt?.isCustomInput) {
          this.state.modal.focusArea = 'input'
          this.render()
        } else {
          this.state.modal.focusArea = 'choices'
          void this.handleReplySubmit()
        }
        return
      }
      case 'reply-focus-input': {
        if (this.state.modal.type !== 'reply' || this.state.modal.sending) return
        const menu = this.state.modal.item.choiceMenu
        this.state.modal.focusArea = 'input'
        if (menu) {
          const customIdx = menu.options.findIndex((o) => o.isCustomInput)
          if (customIdx >= 0) {
            this.state.modal.selectedChoiceIndex = customIdx
          }
        }
        this.render()
        return
      }
      case 'reply-submit':
        void this.handleReplySubmit()
        return
      case 'settings-tab': {
        if (this.state.modal.type !== 'settings') return
        this.switchSettingsSection(payload === 'handoff' ? 'handoff' : 'worktree')
        return
      }
      case 'settings-click-agent': {
        if (this.state.modal.type !== 'settings') return
        const idx = Number(payload)
        const ids = this.getSettingsAgentIds()
        const id = ids[idx]
        if (!id) return
        this.state.modal.section = 'worktree'
        this.state.modal.cursor = idx
        this.state.modal.defaultAgent = id
        if (!this.state.modal.allowedAgents.includes(id)) {
          this.state.modal.allowedAgents.push(id)
        }
        this.render()
        return
      }
      case 'settings-toggle-allowed': {
        if (this.state.modal.type !== 'settings') return
        const idx = Number(payload)
        const ids = this.getSettingsAgentIds()
        const id = ids[idx]
        if (!id) return
        this.state.modal.section = 'worktree'
        this.state.modal.cursor = idx
        if (id !== this.state.modal.defaultAgent) {
          if (this.state.modal.allowedAgents.includes(id)) {
            this.state.modal.allowedAgents = this.state.modal.allowedAgents.filter((a) => a !== id)
          } else {
            this.state.modal.allowedAgents.push(id)
          }
        }
        this.render()
        return
      }
      case 'settings-click-handoff': {
        if (this.state.modal.type !== 'settings') return
        const idx = Number(payload)
        const ids = this.getSettingsAgentIds()
        if (!Number.isInteger(idx) || idx < 0 || idx > ids.length) return
        this.state.modal.section = 'handoff'
        this.state.modal.cursor = idx
        this.state.modal.handoffAgent = idx === 0 ? null : ids[idx - 1] ?? null
        this.render()
        return
      }
      case 'settings-save':
        void this.handleSettingsSave()
        return
    }
  }

  private handleEvent(ev: InputEvent) {
    this.clearError()
    if (ev.type === 'mouse') {
      this.handleMouse(ev)
      return
    }
    if (ev.type === 'key' && ev.ctrl && ev.key === 'c') {
      this.quit(0)
      return
    }

    if (this.state.modal.type !== 'none') {
      this.handleModalInput(ev)
      return
    }

    const c = this.state.composer
    const slashOpen = isSlashMenuOpen(c.text)

    if (ev.type === 'paste') {
      const repoPath = this.state.snapshot?.repoPath || this.targetPath
      try {
        const attached = attachLocalFilePaths(repoPath, ev.text)
        if (attached.length > 0) {
          for (const att of attached) {
            const next = appendInlineAttachment(c.text, c.attachments, att)
            c.text = next.text
            c.attachments = next.attachments
          }
          c.slashIndex = 0
          this.render()
          return
        }
      } catch (err) {
        this.showError(err instanceof Error ? err.message : String(err))
        return
      }
      c.text += ev.text
      c.slashIndex = 0
      this.render()
      return
    }

    if (ev.type === 'key') {
      if (ev.key === 'tab' && ev.shift) {
        this.cycleIssueKind()
        return
      }
      if (ev.ctrl && ev.key === 'v') {
        void this.handlePasteClipboardImage()
        return
      }
      if (ev.ctrl && ev.key === 'u') {
        c.text = ''
        c.attachments = []
        c.slashIndex = 0
        this.render()
        return
      }

      if (slashOpen) {
        const matches = filterSlashCommands(c.text)
        if (ev.key === 'up') {
          if (matches.length > 0) {
            c.slashIndex = (c.slashIndex - 1 + matches.length) % matches.length
            this.render()
          }
          return
        }
        if (ev.key === 'down') {
          if (matches.length > 0) {
            c.slashIndex = (c.slashIndex + 1) % matches.length
            this.render()
          }
          return
        }
        if (ev.key === 'tab') {
          const picked = matches[Math.max(0, Math.min(c.slashIndex, matches.length - 1))]
          if (picked) {
            c.text = picked.takesArg ? `${picked.name} ` : picked.name
            c.slashIndex = 0
            this.render()
          }
          return
        }
        if (ev.key === 'escape') {
          c.text = ''
          c.slashIndex = 0
          this.render()
          return
        }
        if (ev.key === 'enter') {
          const picked = matches[Math.max(0, Math.min(c.slashIndex, matches.length - 1))]
          if (picked) {
            this.executeSlashCommand(picked.id, '')
          } else {
            this.showError(
              pick({
                es: `Comando desconocido: ${c.text.trim()}`,
                en: `Unknown command: ${c.text.trim()}`,
                zh: `未知命令：${c.text.trim()}`
              })
            )
          }
          return
        }
      }

      if (ev.key === 'escape') {
        if (c.text || c.attachments.length > 0 || c.followUpOf !== null) {
          c.text = ''
          c.attachments = []
          c.followUpOf = null
          c.slashIndex = 0
          this.render()
        }
        return
      }
      if (ev.key === 'backspace') {
        if (c.text.length > 0 || c.attachments.length > 0) {
          const next = backspaceWithInlineAttachments(c.text, c.attachments)
          c.text = next.text
          c.attachments = next.attachments
          c.slashIndex = 0
          this.render()
        }
        return
      }
      if (ev.key === 'enter') {
        if (ev.shift) {
          c.text += '\n'
          this.render()
          return
        }
        const trimmed = c.text.trim()
        if (!trimmed) {
          this.openCurrentMainRow()
          return
        }
        if (trimmed.startsWith('/')) {
          const parsed = parseSlashCommand(trimmed)
          if (parsed?.kind === 'command') {
            this.executeSlashCommand(parsed.command.id, parsed.arg)
          } else if (parsed?.kind === 'unknown') {
            this.showError(
              pick({
                es: `Comando desconocido: ${parsed.name}`,
                en: `Unknown command: ${parsed.name}`,
                zh: `未知命令：${parsed.name}`
              })
            )
          }
          return
        }
        void this.handleComposerSubmit()
        return
      }
      if (ev.key === 'up') {
        this.moveSelection(-1)
        return
      }
      if (ev.key === 'down') {
        this.moveSelection(1)
        return
      }
      if (ev.key === 'tab' && !c.text) {
        this.dispatchAction('switch-tab', this.state.activeTab === 'issues' ? 'prs' : 'issues')
        return
      }
      if (ev.key === 'left' && !c.text) {
        this.state.activePane = 'main'
        this.render()
        return
      }
      if (ev.key === 'right' && !c.text) {
        this.state.activePane = 'attention'
        this.render()
        return
      }
      return
    }

    if (ev.type === 'text') {
      c.text += ev.text
      c.slashIndex = 0
      this.render()
    }
  }

  private handleMouse(ev: Extract<InputEvent, { type: 'mouse' }>) {
    if (ev.kind === 'scrollUp' || ev.kind === 'scrollDown') {
      if (this.state.modal.type === 'none') {
        const delta = ev.kind === 'scrollUp' ? -1 : 1
        if (isSlashMenuOpen(this.state.composer.text)) {
          const matches = filterSlashCommands(this.state.composer.text)
          if (matches.length > 0) {
            this.state.composer.slashIndex =
              (this.state.composer.slashIndex + delta + matches.length) % matches.length
            this.render()
          }
          return
        }
        this.moveSelection(delta)
      }
      return
    }
    if (ev.kind === 'press' && ev.button === 'left' && this.lastBuffer) {
      const hit = this.lastBuffer.hitTest(ev.x, ev.y)
      if (hit) {
        this.dispatchAction(hit.action, hit.payload)
      }
    }
  }

  private handleModalInput(ev: InputEvent) {
    const modal = this.state.modal
    if (modal.type === 'none') return

    if (ev.type === 'key' && ev.key === 'escape') {
      this.state.modal = { type: 'none' }
      this.render()
      return
    }

    if (modal.type === 'settings') {
      const ids = this.getSettingsAgentIds()
      const maxIndex = modal.section === 'worktree' ? Math.max(0, ids.length - 1) : ids.length
      if (ev.type === 'key') {
        if (ev.key === 'tab' || ev.key === 'left' || ev.key === 'right') {
          this.switchSettingsSection(modal.section === 'worktree' ? 'handoff' : 'worktree')
        } else if (ev.key === 'up') {
          modal.cursor = Math.max(0, modal.cursor - 1)
          this.render()
        } else if (ev.key === 'down') {
          modal.cursor = Math.min(maxIndex, modal.cursor + 1)
          this.render()
        } else if (ev.key === 'enter') {
          if (modal.section === 'worktree') {
            const id = ids[modal.cursor]
            if (id) {
              modal.defaultAgent = id
              if (!modal.allowedAgents.includes(id)) modal.allowedAgents.push(id)
              this.render()
            }
          } else {
            modal.handoffAgent = modal.cursor === 0 ? null : ids[modal.cursor - 1] ?? null
            this.render()
          }
        } else if (ev.ctrl && ev.key === 's') {
          void this.handleSettingsSave()
        }
      } else if (ev.type === 'text') {
        if (ev.text === '1') {
          this.switchSettingsSection('worktree')
        } else if (ev.text === '2') {
          this.switchSettingsSection('handoff')
        } else if (ev.text === ' ') {
          if (modal.section === 'worktree') {
            const id = ids[modal.cursor]
            if (id && id !== modal.defaultAgent) {
              if (modal.allowedAgents.includes(id)) {
                modal.allowedAgents = modal.allowedAgents.filter((a) => a !== id)
              } else {
                modal.allowedAgents.push(id)
              }
              this.render()
            }
          } else {
            modal.handoffAgent = modal.cursor === 0 ? null : ids[modal.cursor - 1] ?? null
            this.render()
          }
        }
      }
      return
    }

    if (modal.type === 'reply') {
      const menu = modal.item.choiceMenu
      const hasMenu = Boolean(menu && menu.options.length > 0)
      const focusCustomInputIfAvailable = () => {
        modal.focusArea = 'input'
        if (menu) {
          const customIdx = menu.options.findIndex((o) => o.isCustomInput)
          if (customIdx >= 0) {
            modal.selectedChoiceIndex = customIdx
          }
        }
      }

      if (ev.type === 'key') {
        if (hasMenu && menu && (ev.key === 'up' || ev.key === 'down')) {
          const current = modal.selectedChoiceIndex ?? menu.activeIndex ?? 0
          const nextIdx =
            ev.key === 'up'
              ? Math.max(0, current - 1)
              : Math.min(menu.options.length - 1, current + 1)
          modal.selectedChoiceIndex = nextIdx
          modal.focusArea = menu.options[nextIdx]?.isCustomInput ? 'input' : 'choices'
          this.render()
        } else if (hasMenu && ev.key === 'tab') {
          const currentFocus = modal.focusArea ?? 'choices'
          if (currentFocus === 'choices') {
            focusCustomInputIfAvailable()
          } else {
            modal.focusArea = 'choices'
          }
          this.render()
        } else if (ev.key === 'enter') {
          if (hasMenu && menu) {
            const idx = Math.max(
              0,
              Math.min(modal.selectedChoiceIndex ?? menu.activeIndex ?? 0, menu.options.length - 1)
            )
            const opt = menu.options[idx]
            const focusArea = modal.focusArea ?? (opt?.isCustomInput ? 'input' : 'choices')
            if (opt?.isCustomInput && focusArea === 'choices' && !modal.text.trim() && modal.attachments.length === 0) {
              modal.focusArea = 'input'
              this.render()
              return
            }
          }
          void this.handleReplySubmit()
        } else if (ev.ctrl && ev.key === 'v') {
          if (hasMenu && modal.focusArea !== 'input') {
            focusCustomInputIfAvailable()
          }
          void this.handlePasteClipboardImage()
        } else if (ev.ctrl && ev.key === 'u') {
          modal.text = ''
          modal.attachments = []
          this.render()
        } else if (ev.key === 'backspace') {
          const next = backspaceWithInlineAttachments(modal.text, modal.attachments)
          modal.text = next.text
          modal.attachments = next.attachments
          this.render()
        }
      } else if (ev.type === 'paste') {
        if (hasMenu && modal.focusArea !== 'input') {
          focusCustomInputIfAvailable()
        }
        const repoPath = this.state.snapshot?.repoPath || this.targetPath
        try {
          const attached = attachLocalFilePaths(repoPath, ev.text)
          if (attached.length > 0) {
            for (const att of attached) {
              const next = appendInlineAttachment(modal.text, modal.attachments, att)
              modal.text = next.text
              modal.attachments = next.attachments
            }
            this.render()
            return
          }
        } catch (err) {
          this.showError(err instanceof Error ? err.message : String(err))
          return
        }
        modal.text += ev.text.replace(/\r?\n/g, ' ')
        this.render()
      } else if (ev.type === 'text') {
        if (hasMenu && modal.focusArea !== 'input') {
          focusCustomInputIfAvailable()
        }
        modal.text += ev.text
        this.render()
      }
    }
  }

  private async handlePasteClipboardImage() {
    const repoPath = this.state.snapshot?.repoPath || this.targetPath
    let attached: SavedAttachment[]
    try {
      attached = await captureClipboardAttachments(repoPath)
    } catch (err) {
      this.showError(err instanceof Error ? err.message : String(err))
      return
    }
    if (attached.length === 0) {
      this.showError(
        pick({
          es: 'No se detectó ninguna imagen o archivo en el portapapeles',
          en: 'No image or file detected in clipboard',
          zh: '剪贴板中未检测到图片或文件'
        })
      )
      return
    }
    if (this.state.modal.type === 'reply') {
      for (const att of attached) {
        const next = appendInlineAttachment(this.state.modal.text, this.state.modal.attachments, att)
        this.state.modal.text = next.text
        this.state.modal.attachments = next.attachments
      }
      this.render()
      return
    }
    const c = this.state.composer
    for (const att of attached) {
      const next = appendInlineAttachment(c.text, c.attachments, att)
      c.text = next.text
      c.attachments = next.attachments
    }
    c.slashIndex = 0
    this.render()
  }

  private async handleComposerSubmit(overrideText?: string) {
    const c = this.state.composer
    if (c.submitting) return
    const rawText = overrideText !== undefined ? overrideText : c.text
    const cleanedText = stripInlineAttachmentTokens(rawText, c.attachments)
    const { title, details } = splitComposerText(cleanedText)
    if (!title) {
      this.showError(
        pick({
          es: 'Escribí primero una descripción de lo que necesitás',
          en: 'Please enter a task description first',
          zh: '请先输入需求描述'
        })
      )
      return
    }
    const snap = this.state.snapshot
    const repoPath = snap?.repoPath || this.targetPath
    const attachments = [...c.attachments]
    const followUpOf = c.followUpOf
    c.submitting = true
    this.render()
    try {
      const existingIssueNumbers = snap
        ? Array.from(
            new Set([
              ...snap.inProgress
                .map((i) => i.issueNumber)
                .filter((n): n is number => typeof n === 'number'),
              ...snap.completed.map((i) => i.issueNumber),
              ...snap.needsYou
                .filter(
                  (i): i is Extract<NeedsYouItem, { kind: 'issue-attention' }> =>
                    i.kind === 'issue-attention'
                )
                .map((i) => i.issueNumber)
            ])
          )
        : undefined
      await submitIssueFromTui({
        repoPath,
        repository: snap?.repository ?? null,
        autopilotInstalled: Boolean(snap?.autopilotInstalled),
        defaultAgent: snap?.defaultAgent ?? null,
        handoffAgent: snap?.handoffAgent ?? null,
        mode: c.mode,
        kind: c.kind,
        title,
        details,
        followUpOf,
        savedAttachments: attachments,
        existingIssueNumbers,
        pendingHandoffs: this.pendingHandoffs
      })
      c.text = ''
      c.attachments = []
      c.followUpOf = null
      c.slashIndex = 0
      c.submitting = false
      this.render()
      void this.refresh(true)
    } catch (err) {
      c.submitting = false
      this.showError(err instanceof Error ? err.message : String(err))
    }
  }

  private async handleReplySubmit() {
    if (this.state.modal.type !== 'reply' || this.state.modal.sending) return
    const modal = this.state.modal
    modal.sending = true
    this.render()
    try {
      const cleanedMessage = stripInlineAttachmentTokens(modal.text, modal.attachments)
      const menu = modal.item.choiceMenu
      if (menu && menu.options.length > 0) {
        const selectedIdx = Math.max(
          0,
          Math.min(modal.selectedChoiceIndex ?? menu.activeIndex ?? 0, menu.options.length - 1)
        )
        const selectedOpt = menu.options[selectedIdx]
        const focusArea = modal.focusArea ?? (selectedOpt?.isCustomInput ? 'input' : 'choices')

        if (focusArea === 'choices' && !selectedOpt?.isCustomInput) {
          await this.selectAgentChoice({
            terminalId: modal.item.terminalId,
            activeIndex: menu.activeIndex,
            targetIndex: selectedIdx,
            isCustomInput: false
          })
        } else if (selectedOpt?.isCustomInput) {
          await this.selectAgentChoice({
            terminalId: modal.item.terminalId,
            activeIndex: menu.activeIndex,
            targetIndex: selectedIdx,
            isCustomInput: true,
            customText: cleanedMessage,
            attachments: modal.attachments
          })
        } else {
          const customIdx = menu.options.findIndex((o) => o.isCustomInput)
          if (customIdx >= 0) {
            await this.selectAgentChoice({
              terminalId: modal.item.terminalId,
              activeIndex: menu.activeIndex,
              targetIndex: customIdx,
              isCustomInput: true,
              customText: cleanedMessage,
              attachments: modal.attachments
            })
          } else {
            await this.replyAgent(modal.item.terminalId, cleanedMessage, modal.attachments)
          }
        }
      } else {
        await this.replyAgent(modal.item.terminalId, cleanedMessage, modal.attachments)
      }
      this.state.modal = { type: 'none' }
      this.render()
      void this.refresh(true)
    } catch (err) {
      modal.sending = false
      this.showError(err instanceof Error ? err.message : String(err))
    }
  }

  private async handleApproveAgent(item: Extract<NeedsYouItem, { kind: 'agent-question' }>) {
    if (this.state.busyIds.has(item.id)) return
    this.state.busyIds.add(item.id)
    this.render()
    try {
      await this.replyAgent(
        item.terminalId,
        pick({
          es: 'De acuerdo, continuá con la ejecución',
          en: 'Approved, please continue',
          zh: '同意，请继续执行'
        })
      )
      void this.refresh(true)
    } catch (err) {
      this.showError(err instanceof Error ? err.message : String(err))
    } finally {
      this.state.busyIds.delete(item.id)
      this.render()
    }
  }

  private async handleIssueAction(
    item: Extract<NeedsYouItem, { kind: 'issue-attention' }>,
    action: 'retry' | 'discard'
  ) {
    if (this.state.busyIds.has(item.id)) return
    const repoPath = this.state.snapshot?.repoPath || this.targetPath
    this.state.busyIds.add(item.id)
    this.render()
    try {
      await runIssueAdminAction(repoPath, item.url, action)
      void this.refresh(true)
    } catch (err) {
      this.showError(err instanceof Error ? err.message : String(err))
    } finally {
      this.state.busyIds.delete(item.id)
      this.render()
    }
  }

  private async handleSyncDivergedBranch(
    item: Extract<NeedsYouItem, { kind: 'system-alert' }>
  ) {
    if (!item.syncBranch || this.state.busyIds.has(item.id)) return
    const snap = this.state.snapshot
    const repoPath = snap?.repoPath || this.targetPath
    this.state.busyIds.add(item.id)
    this.render()
    try {
      await syncDivergedBranchFromTui({
        repoPath,
        syncBranch: item.syncBranch,
        defaultAgent: snap?.defaultAgent ?? snap?.preferredAgent ?? null
      })
      void this.refresh(true)
    } catch (err) {
      this.showError(err instanceof Error ? err.message : String(err))
    } finally {
      this.state.busyIds.delete(item.id)
      this.render()
    }
  }

  private async handleToggleWorkerMode(arg: string) {
    const snap = this.state.snapshot
    const repoPath = snap?.repoPath || this.targetPath
    const agent = snap?.defaultAgent || snap?.preferredAgent || 'codex'
    const allowedAgents = snap?.allowedAgents?.length ? snap.allowedAgents : [agent]
    const lower = arg.trim().toLowerCase()
    const nextMode: 'standard' | 'lite' = ['off', 'standard', 'full', '关闭', '标准'].includes(lower)
      ? 'standard'
      : ['on', 'lite', 'solo', '开启', '轻量'].includes(lower)
        ? 'lite'
        : snap?.workerMode === 'lite'
          ? 'standard'
          : 'lite'

    this.state.loading = true
    this.render()
    try {
      await saveAgentConfig({
        repoPath,
        defaultAgent: agent,
        allowedAgents,
        handoffAgent: snap?.handoffAgent ?? undefined,
        workerMode: nextMode
      })
      if (nextMode === 'lite' && this.state.composer.mode === 'handoff') {
        this.state.composer.mode = 'direct'
      }
      if (this.state.snapshot) {
        this.state.snapshot.workerMode = nextMode
      }
      void this.refresh(true)
    } catch (err) {
      this.state.loading = false
      this.showError(err instanceof Error ? err.message : String(err))
    }
  }

  private async handleEnableAutopilot() {
    const snap = this.state.snapshot
    const repoPath = snap?.repoPath || this.targetPath
    const agent = snap?.defaultAgent || snap?.preferredAgent || 'codex'
    const allowedAgents = snap?.allowedAgents?.length ? snap.allowedAgents : [agent]
    this.state.loading = true
    this.render()
    try {
      await saveAgentConfig({
        repoPath,
        defaultAgent: agent,
        allowedAgents,
        handoffAgent: snap?.handoffAgent ?? undefined
      })
      void this.refresh(true)
    } catch (err) {
      this.state.loading = false
      this.showError(err instanceof Error ? err.message : String(err))
    }
  }

  private async handleStopAutopilot() {
    const snap = this.state.snapshot
    if (snap && !snap.autopilotInstalled) {
      this.showError(
        pick({
          es: 'Este proyecto todavía no tiene Autopilot activado',
          en: 'Autopilot is not enabled for this project yet',
          zh: '当前项目尚未开启自动处理循环'
        })
      )
      return
    }
    const repoPath = snap?.repoPath || this.targetPath
    this.state.loading = true
    this.render()
    try {
      await stopAutopilot({ repoPath })
      if (this.state.snapshot) {
        this.state.snapshot.autopilotRunning = false
      }
      void this.refresh(true)
    } catch (err) {
      this.state.loading = false
      this.showError(err instanceof Error ? err.message : String(err))
    }
  }

  private async handleSettingsSave() {
    if (this.state.modal.type !== 'settings' || this.state.modal.saving) return
    const modal = this.state.modal
    const repoPath = this.state.snapshot?.repoPath || this.targetPath
    modal.saving = true
    this.render()
    try {
      await saveAgentConfig({
        repoPath,
        defaultAgent: modal.defaultAgent,
        allowedAgents: modal.allowedAgents,
        handoffAgent: modal.handoffAgent
      })
      if (this.state.snapshot) {
        this.state.snapshot.defaultAgent = modal.defaultAgent
        this.state.snapshot.allowedAgents = Array.from(new Set([modal.defaultAgent, ...modal.allowedAgents]))
        this.state.snapshot.handoffAgent = modal.handoffAgent
      }
      this.state.modal = { type: 'none' }
      this.render()
      void this.refresh(true)
    } catch (err) {
      modal.saving = false
      this.showError(err instanceof Error ? err.message : String(err))
    }
  }
}

// Run when executed directly
const isDirectEntry =
  typeof process !== 'undefined' &&
  process.argv[1] &&
  resolve(process.argv[1]).endsWith('app.ts')

if (isDirectEntry) {
  const { targetPath, title } = parseTuiCliArgs(process.argv.slice(2))
  const app = new IssueBoardTui(targetPath, { title })
  app.start()
}
