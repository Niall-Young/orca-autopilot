import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  AgentAttentionStabilityTracker,
  buildAutopilotInstallArgs,
  buildHandoffPrompt,
  buildIssueBody,
  buildLocalDevPrompt,
  buildSystemHealthAlerts,
  classifyAutopilotManagedSession,
  createAgentReadyIssue,
  extractTerminalQuestion,
  extractTerminalQuestionDetails,
  fetchGithubPullRequests,
  findAutopilotConfigForRepo,
  findBundledHandoffSkill,
  hasAutopilotReceipt,
  hasHandoffCreatedIssue,
  inferRepoPathConflictGroups,
  isAutopilotRuntimeOutdated,
  listInstalledAgents,
  looksLikeDuplicateOrConfirmationQuestion,
  mergeBoardItems,
  normalizePullRequests,
  parseGithubRepoFromRemote,
  parseTerminalChoiceMenu,
  readLedgerIssues,
  resolvePreferredAgent,
  saveAttachmentsLocally,
  summarizePrChecks,
  syncBundledSkillsAndCli,
  TRANSIENT_ATTENTION_DEBOUNCE_MS
} from './board-data'

test('parseGithubRepoFromRemote handles SSH and HTTPS GitHub URLs', () => {
  assert.equal(
    parseGithubRepoFromRemote('git@github.com:Niall-Young/orca-autopilot.git'),
    'Niall-Young/orca-autopilot'
  )
  assert.equal(
    parseGithubRepoFromRemote('https://github.com/Niall-Young/orca-autopilot.git'),
    'Niall-Young/orca-autopilot'
  )
  assert.equal(parseGithubRepoFromRemote('https://gitlab.com/org/repo.git'), null)
})

test('buildIssueBody includes kind, details, follow-up, and local attachment paths', () => {
  const body = buildIssueBody('bug', '导出按钮无响应', '点击页面右上角导出按钮后没有下载', 42, [
    {
      name: 'error.png',
      mimeType: 'image/png',
      size: 2048,
      path: '/tmp/attachments/01-error.png'
    }
  ])
  assert.equal(body.includes('问题修复 (Bug)'), true)
  assert.equal(body.includes('针对 #42 的后续调整'), true)
  assert.equal(body.includes('点击页面右上角导出按钮后没有下载'), true)
  assert.equal(body.includes('## 附件（本地截图与文件）'), true)
  assert.equal(body.includes('/tmp/attachments/01-error.png'), true)
})

test('saveAttachmentsLocally writes decoded files into isolated state folder', () => {
  const tempState = mkdtempSync(join(tmpdir(), 'issue-board-test-'))
  try {
    const content = Buffer.from('hello screenshot bytes')
    const saved = saveAttachmentsLocally(
      '/Users/demo/my-project',
      [
        {
          name: 'bug shot.png',
          mimeType: 'image/png',
          size: content.byteLength,
          base64: content.toString('base64')
        }
      ],
      tempState
    )
    assert.equal(saved.length, 1)
    assert.equal(existsSync(saved[0].path), true)
    assert.equal(readFileSync(saved[0].path, 'utf8'), 'hello screenshot bytes')
    assert.equal(saved[0].path.includes('my-project'), true)
  } finally {
    rmSync(tempState, { recursive: true, force: true })
  }
})

test('extractTerminalQuestion strips ANSI codes and returns concise tail', () => {
  const raw = '\u001b[32m✓ Done\u001b[0m\n────────────\n请问默认勾选记住密码吗？(y/n)\n'
  const result = extractTerminalQuestion(raw)
  assert.equal(result.includes('\u001b'), false)
  assert.equal(result.includes('请问默认勾选记住密码吗？'), true)
})

test('mergeBoardItems separates needsYou, inProgress, and completed cleanly', () => {
  const merged = mergeBoardItems({
    agentQuestions: [
      {
        id: 'agent-t1',
        kind: 'agent-question',
        title: '登录页改动',
        question: '要默认勾选记住密码吗？',
        terminalId: 't1',
        workspaceId: 'w1',
        agentName: 'codex',
        state: 'waiting',
        updatedAt: '2026-11-26T05:00:00Z'
      }
    ],
    ledgerRows: [
      {
        node_id: 'n1',
        repository: 'owner/repo',
        issue_number: 1,
        url: 'https://github.com/owner/repo/issues/1',
        title: '修复首页白屏',
        created_at: '2026-11-26T01:00:00Z',
        issue_updated_at: '2026-11-26T02:00:00Z',
        status: 'merged',
        attempts: 1,
        summary: '已修复空数据导致的白屏问题',
        pr_url: 'https://github.com/owner/repo/pull/10',
        merged_at: '2026-11-26T02:00:00Z',
        attempt_status: 'merged',
        attempt_summary: '已修复空数据导致的白屏问题'
      },
      {
        node_id: 'n2',
        repository: 'owner/repo',
        issue_number: 2,
        url: 'https://github.com/owner/repo/issues/2',
        title: '支持深色模式',
        created_at: '2026-11-26T03:00:00Z',
        issue_updated_at: '2026-11-26T03:30:00Z',
        status: 'running',
        attempts: 1,
        summary: null,
        pr_url: null,
        merged_at: null,
        attempt_status: 'running',
        attempt_summary: null
      },
      {
        node_id: 'n3',
        repository: 'owner/repo',
        issue_number: 3,
        url: 'https://github.com/owner/repo/issues/3',
        title: '修改支付回调',
        created_at: '2026-11-26T03:00:00Z',
        issue_updated_at: '2026-11-26T04:00:00Z',
        status: 'needs-human',
        attempts: 1,
        summary: '涉及支付逻辑，需要人工确认',
        pr_url: null,
        merged_at: null,
        attempt_status: 'needs-human',
        attempt_summary: '涉及支付逻辑，需要人工确认'
      }
    ],
    githubIssues: [
      {
        number: 4,
        title: '新加的排队任务',
        state: 'OPEN',
        url: 'https://github.com/owner/repo/issues/4',
        createdAt: '2026-11-26T04:30:00Z',
        updatedAt: '2026-11-26T04:30:00Z',
        closedAt: null,
        labels: [{ name: 'agent-ready' }]
      }
    ]
  })

  assert.equal(merged.needsYou.length, 2)
  assert.equal(merged.inProgress.length, 2)
  assert.equal(merged.completed.length, 1)
  assert.equal(merged.completed[0].prUrl, 'https://github.com/owner/repo/pull/10')
})

test('buildHandoffPrompt embeds skill paths, attachments, follow-up, and autopilot label rule', () => {
  const prompt = buildHandoffPrompt({
    repoPath: '/Users/demo/project',
    repository: 'owner/repo',
    kind: 'bug',
    title: '导出按钮点击无反应',
    details: '点击右上角导出后没有任何下载动作',
    followUpOf: 18,
    savedAttachments: [
      {
        name: 'shot.png',
        mimeType: 'image/png',
        size: 1024,
        path: '/tmp/attachments/01-shot.png'
      }
    ],
    autopilotInstalled: true,
    skillPaths: {
      skillMdPath: '/repo/github-issue-handoff/SKILL.md',
      templatesPath: '/repo/github-issue-handoff/references/issue-templates.md'
    }
  })

  assert.equal(prompt.includes('github-issue-handoff'), true)
  assert.equal(prompt.includes('/repo/github-issue-handoff/SKILL.md'), true)
  assert.equal(prompt.includes('/repo/github-issue-handoff/references/issue-templates.md'), true)
  assert.equal(prompt.includes('https://github.com/owner/repo'), true)
  assert.equal(prompt.includes('Bug（问题修复）'), true)
  assert.equal(prompt.includes('针对 #18 的后续调整'), true)
  assert.equal(prompt.includes('/tmp/attachments/01-shot.png'), true)
  assert.equal(prompt.includes('agent-ready'), true)
})

test('resolvePreferredAgent prefers autopilot default, then Orca default, then codex', async () => {
  const fromAutopilot = await resolvePreferredAgent('claude', async () => {
    throw new Error('should not call runner when autopilotDefaultAgent is set')
  })
  assert.equal(fromAutopilot, 'claude')

  const fromOrca = await resolvePreferredAgent(null, async () => ({
    stdout: JSON.stringify({
      ok: true,
      result: {
        agents: [
          { id: 'codex', default: false },
          { id: 'antigravity', default: true }
        ]
      }
    }),
    stderr: '',
    exitCode: 0
  }))
  assert.equal(fromOrca, 'antigravity')

  const fallback = await resolvePreferredAgent(null, async () => ({
    stdout: '',
    stderr: 'not available',
    exitCode: 1
  }))
  assert.equal(fallback, 'codex')
})

test('findBundledHandoffSkill locates sibling SKILL.md and issue-templates.md', () => {
  const root = mkdtempSync(join(tmpdir(), 'handoff-skill-test-'))
  try {
    const pluginDir = join(root, 'orca-plugin')
    const skillDir = join(root, 'github-issue-handoff')
    const refDir = join(skillDir, 'references')
    mkdirSync(pluginDir, { recursive: true })
    mkdirSync(refDir, { recursive: true })
    writeFileSync(join(skillDir, 'SKILL.md'), '# skill', 'utf8')
    writeFileSync(join(refDir, 'issue-templates.md'), '# templates', 'utf8')

    const found = findBundledHandoffSkill(pluginDir)
    assert.equal(found?.skillMdPath, join(skillDir, 'SKILL.md'))
    assert.equal(found?.templatesPath, join(refDir, 'issue-templates.md'))
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})

test('summarizePrChecks and normalizePullRequests classify CI and sort OPEN PRs first', async () => {
  assert.equal(summarizePrChecks([]), 'none')
  assert.equal(summarizePrChecks([{ status: 'COMPLETED', conclusion: 'SUCCESS' }]), 'passing')
  assert.equal(summarizePrChecks([{ status: 'IN_PROGRESS' }]), 'pending')
  assert.equal(
    summarizePrChecks([
      { status: 'COMPLETED', conclusion: 'SUCCESS' },
      { status: 'COMPLETED', conclusion: 'FAILURE' }
    ]),
    'failing'
  )

  const normalized = normalizePullRequests([
    {
      number: 10,
      title: '已合并的旧 PR',
      state: 'MERGED',
      isDraft: false,
      url: 'https://github.com/owner/repo/pull/10',
      headRefName: 'fix/old',
      baseRefName: 'main',
      author: { login: 'alice' },
      mergeable: 'UNKNOWN',
      reviewDecision: 'APPROVED',
      statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'SUCCESS' }],
      updatedAt: '2026-11-26T06:00:00Z',
      mergedAt: '2026-11-26T06:00:00Z'
    },
    {
      number: 12,
      title: '正在运行的 PR',
      state: 'OPEN',
      isDraft: true,
      url: 'https://github.com/owner/repo/pull/12',
      headRefName: 'feat/new',
      baseRefName: 'main',
      author: { login: 'bob' },
      mergeable: 'MERGEABLE',
      reviewDecision: null,
      statusCheckRollup: [{ status: 'IN_PROGRESS' }],
      updatedAt: '2026-11-26T05:00:00Z',
      mergedAt: null
    }
  ])

  assert.equal(normalized.length, 2)
  assert.equal(normalized[0].number, 12)
  assert.equal(normalized[0].ciStatus, 'pending')
  assert.equal(normalized[0].isDraft, true)
  assert.equal(normalized[1].number, 10)
  assert.equal(normalized[1].ciStatus, 'passing')

  const fetched = await fetchGithubPullRequests('/tmp/repo', async () => ({
    stdout: JSON.stringify([
      {
        number: 15,
        title: 'PR from gh',
        state: 'OPEN',
        url: 'https://github.com/owner/repo/pull/15',
        headRefName: 'issue-9',
        baseRefName: 'main',
        author: { login: 'dev' },
        statusCheckRollup: [],
        updatedAt: '2026-11-26T07:00:00Z'
      }
    ]),
    stderr: '',
    exitCode: 0
  }))
  assert.equal(fetched.length, 1)
  assert.equal(fetched[0].number, 15)
  assert.equal(fetched[0].ciStatus, 'none')
})

test('listInstalledAgents parses Orca CLI JSON and deduplicates ids', async () => {
  const agents = await listInstalledAgents(async () => ({
    stdout: JSON.stringify({
      ok: true,
      result: {
        agents: [
          { id: 'claude', name: 'Claude', default: false },
          { id: 'antigravity', name: 'Antigravity', default: true },
          { id: 'claude', name: 'Claude Duplicate', default: false }
        ]
      }
    }),
    stderr: '',
    exitCode: 0
  }))
  assert.equal(agents.length, 2)
  assert.equal(agents[0].id, 'claude')
  assert.equal(agents[0].isDefault, false)
  assert.equal(agents[1].id, 'antigravity')
  assert.equal(agents[1].isDefault, true)

  const empty = await listInstalledAgents(async () => ({
    stdout: '',
    stderr: 'failed',
    exitCode: 1
  }))
  assert.equal(empty.length, 0)
})

test('findAutopilotConfigForRepo reads agent and policy settings and buildAutopilotInstallArgs preserves them', () => {
  const stateRoot = mkdtempSync(join(tmpdir(), 'autopilot-config-test-'))
  try {
    const repoDir = join(stateRoot, 'repo-a')
    mkdirSync(repoDir, { recursive: true })
    writeFileSync(
      join(repoDir, 'autopilot.json'),
      JSON.stringify({
        schema_version: 3,
        state_db: 'state.sqlite3',
        max_concurrent_workers: 2,
        max_attempts: 3,
        worker_timeout_seconds: 1800,
        heartbeat_timeout_seconds: 600,
        policy: {
          publication: 'pr-only',
          merge_method: 'rebase',
          pre_merge_commands: ['npm test'],
          require_ci: false
        },
        orca: {
          default_agent: 'codex',
          allowed_agents: ['codex', 'claude']
        },
        repositories: [
          {
            repository: 'owner/demo',
            repo_path: '/Users/demo/project',
            labels: ['custom-ready']
          }
        ]
      }),
      'utf8'
    )

    const found = findAutopilotConfigForRepo('/Users/demo/project', 'owner/demo', stateRoot)
    assert.equal(found?.defaultAgent, 'codex')
    assert.deepEqual(found?.allowedAgents, ['codex', 'claude'])
    assert.equal(found?.publication, 'pr-only')
    assert.equal(found?.requireCi, false)

    const args = buildAutopilotInstallArgs({
      adminScript: '/scripts/autopilot_admin.py',
      repoPath: '/Users/demo/project',
      defaultAgent: 'antigravity',
      allowedAgents: ['antigravity', 'claude', 'codex'],
      existing: found
    })
    assert.deepEqual(args, [
      '/scripts/autopilot_admin.py',
      'install',
      '--repo-path',
      '/Users/demo/project',
      '--agent',
      'antigravity',
      '--allow-agent',
      'claude',
      '--allow-agent',
      'codex',
      '--label',
      'custom-ready',
      '--max-concurrent',
      '2',
      '--max-attempts',
      '3',
      '--worker-timeout',
      '1800',
      '--heartbeat-timeout',
      '600',
      '--publication',
      'pr-only',
      '--merge-method',
      'rebase',
      '--pre-merge-command',
      'npm test',
      '--no-require-ci'
    ])

    const liteArgs = buildAutopilotInstallArgs({
      adminScript: '/opt/autopilot_admin.py',
      repoPath: '/Users/demo/project',
      defaultAgent: 'codex',
      allowedAgents: ['codex'],
      workerMode: 'lite',
      existing: found
    })
    assert.ok(liteArgs.includes('--worker-mode'))
    assert.equal(liteArgs[liteArgs.indexOf('--worker-mode') + 1], 'lite')

    const localPrompt = buildLocalDevPrompt({
      repoPath: '/Users/demo/project',
      branch: 'main',
      title: '修复按钮对齐',
      lockPath: '/tmp/demo/.git/autopilot-local-dev.lock.json'
    })
    assert.ok(localPrompt.includes('单会话本地直改模式'))
    assert.ok(!localPrompt.includes('- 类型：'))
    assert.ok(localPrompt.includes('git pull --rebase origin main'))
    assert.ok(localPrompt.includes('git push origin main'))
    assert.ok(localPrompt.includes('/tmp/demo/.git/autopilot-local-dev.lock.json'))
  } finally {
    rmSync(stateRoot, { recursive: true, force: true })
  }
})

test('isAutopilotRuntimeOutdated detects stale or missing runtime copies', () => {
  const root = mkdtempSync(join(tmpdir(), 'autopilot-runtime-sync-'))
  try {
    const srcDir = join(root, 'src')
    const rtDir = join(root, 'runtime')
    mkdirSync(srcDir, { recursive: true })
    mkdirSync(rtDir, { recursive: true })

    const srcAdmin = join(srcDir, 'autopilot_admin.py')
    const srcWatcher = join(srcDir, 'issue_watcher.py')
    const rtAdmin = join(rtDir, 'autopilot_admin.py')
    const rtWatcher = join(rtDir, 'issue_watcher.py')

    writeFileSync(srcAdmin, 'admin-v2', 'utf8')
    writeFileSync(srcWatcher, 'watcher-v2', 'utf8')

    assert.equal(isAutopilotRuntimeOutdated(srcAdmin, rtAdmin), true)

    writeFileSync(rtAdmin, 'admin-v2', 'utf8')
    writeFileSync(rtWatcher, 'watcher-v1', 'utf8')
    assert.equal(isAutopilotRuntimeOutdated(srcAdmin, rtAdmin), true)

    writeFileSync(rtWatcher, 'watcher-v2', 'utf8')
    assert.equal(isAutopilotRuntimeOutdated(srcAdmin, rtAdmin), false)
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})

test('hasHandoffCreatedIssue avoids false positives on pre-existing duplicate Issue URLs', () => {
  const now = Date.parse('2026-11-26T17:00:00Z')
  const existingIssue = {
    number: 42,
    title: '已有重复 Issue',
    state: 'OPEN' as const,
    url: 'https://github.com/acme/demo/issues/42',
    createdAt: new Date(now - 2 * 60_000).toISOString(),
    updatedAt: new Date(now - 2 * 60_000).toISOString(),
    closedAt: null,
    labels: [{ name: 'agent-ready' }]
  }

  assert.equal(
    hasHandoffCreatedIssue({
      output: '检测到可能重复的 Issue：https://github.com/acme/demo/issues/42，是否还要继续创建？',
      repository: 'acme/demo',
      githubIssues: [existingIssue],
      startedMs: now,
      existingIssueNumbers: [42]
    }),
    false
  )

  assert.equal(
    looksLikeDuplicateOrConfirmationQuestion(
      '检测到可能重复的 Issue：https://github.com/acme/demo/issues/42\n是否还要继续创建？'
    ),
    true
  )
  assert.equal(
    hasHandoffCreatedIssue({
      output: '检测到可能重复的 Issue：https://github.com/acme/demo/issues/42\n是否还要继续创建？',
      repository: 'acme/demo',
      githubIssues: [existingIssue],
      agentUpdatedMs: now
    }),
    false
  )

  assert.equal(
    hasHandoffCreatedIssue({
      output: '已创建 Issue：https://github.com/acme/demo/issues/42',
      repository: 'acme/demo',
      githubIssues: [existingIssue],
      agentUpdatedMs: now
    }),
    true
  )
})

test('hasAutopilotReceipt detects real receipts and ignores template placeholders', () => {
  assert.equal(
    hasAutopilotReceipt(
      'AUTOPILOT_RESULT: {"status":"needs-human","summary":"explain why","run_id":"<assigned run ID>"}'
    ),
    false
  )
  assert.equal(
    hasAutopilotReceipt(
      'Done!\nAUTOPILOT_RESULT: {"status":"ready-for-review","summary":"fixed","run_id":"run-1"}'
    ),
    true
  )
  assert.equal(hasAutopilotReceipt('需求不够明确，请问你想改哪个文件？'), false)
})

test('mergeBoardItems surfaces ready-for-review and pr-only pr-open in needsYou', () => {
  const baseRow = {
    node_id: 'n1',
    repository: 'acme/demo',
    issue_number: 10,
    url: 'https://github.com/acme/demo/issues/10',
    title: '本地验收任务',
    created_at: '2026-11-26T10:00:00Z',
    issue_updated_at: '2026-11-26T10:10:00Z',
    status: 'ready-for-review',
    attempts: 1,
    summary: null,
    pr_url: null,
    merged_at: null,
    attempt_status: 'ready-for-review',
    attempt_summary: null
  }
  const prOpenRow = {
    ...baseRow,
    node_id: 'n2',
    issue_number: 11,
    url: 'https://github.com/acme/demo/issues/11',
    title: 'PR Review 任务',
    status: 'pr-open',
    pr_url: 'https://github.com/acme/demo/pull/99',
    attempt_status: 'pr-open'
  }

  const prOnlyResult = mergeBoardItems({
    ledgerRows: [baseRow, prOpenRow],
    githubIssues: [],
    agentQuestions: [],
    publication: 'pr-only'
  })
  assert.equal(prOnlyResult.needsYou.length, 2)
  assert.equal(prOnlyResult.inProgress.length, 0)

  const autoMergeResult = mergeBoardItems({
    ledgerRows: [baseRow, prOpenRow],
    githubIssues: [],
    agentQuestions: [],
    publication: 'auto-merge'
  })
  assert.equal(autoMergeResult.needsYou.length, 1)
  assert.equal(autoMergeResult.inProgress.length, 1)
})

test('buildSystemHealthAlerts flags gh auth failures and stalled autopilot polling', () => {
  const now = Date.parse('2026-11-26T17:00:00Z')
  const authAlerts = buildSystemHealthAlerts({
    repository: 'acme/demo',
    autopilotInstalled: true,
    githubError: 'To get started with GitHub CLI, please run:  gh auth login',
    ledgerRows: [],
    githubIssues: [],
    nowMs: now
  })
  assert.equal(authAlerts.length, 1)
  assert.equal(authAlerts[0]?.badge, 'GitHub 鉴权失效')

  const stalledAlerts = buildSystemHealthAlerts({
    repository: 'acme/demo',
    autopilotInstalled: true,
    pollIntervalSeconds: 180,
    maxConcurrentWorkers: 3,
    githubError: null,
    ledgerRows: [],
    githubIssues: [
      {
        number: 77,
        title: '超过 15 分钟未认领的 Issue',
        state: 'OPEN',
        url: 'https://github.com/acme/demo/issues/77',
        createdAt: new Date(now - 15 * 60_000).toISOString(),
        updatedAt: new Date(now - 15 * 60_000).toISOString(),
        closedAt: null,
        labels: [{ name: 'agent-ready' }]
      }
    ],
    nowMs: now
  })
  assert.equal(stalledAlerts.length, 1)
  assert.equal(stalledAlerts[0]?.id, 'alert-autopilot-stalled')
  assert.ok(stalledAlerts[0]?.reason.includes('#77'))
})

test('syncBundledSkillsAndCli installs all four skills and CLI links for native orca plugin install', () => {
  const temp = mkdtempSync(join(tmpdir(), 'autopilot-sync-'))
  try {
    const fakeRepo = join(temp, 'installed-plugin')
    const fakeHome = join(temp, 'home')
    mkdirSync(join(fakeHome, '.claude'), { recursive: true })
    mkdirSync(join(fakeHome, '.codex'), { recursive: true })
    mkdirSync(join(fakeRepo, 'scripts'), { recursive: true })
    writeFileSync(join(fakeRepo, 'scripts', 'orca-autopilot'), '#!/usr/bin/env python3\n', 'utf8')
    for (const skill of [
      'github-issue-handoff',
      'github-issue-repair',
      'github-issue-autopilot',
      'github-issue-workflow-update'
    ]) {
      mkdirSync(join(fakeRepo, skill), { recursive: true })
      writeFileSync(join(fakeRepo, skill, 'SKILL.md'), `# ${skill}\n`, 'utf8')
    }
    writeFileSync(join(fakeRepo, 'github-issue-workflow-update', 'VERSION'), '0.2.1\n', 'utf8')

    const first = syncBundledSkillsAndCli(fakeRepo, { homeDir: fakeHome })
    assert.equal(first.syncedSkillDirs.length, 2)
    assert.equal(first.installedCliPaths.length, 2)
    assert.equal(existsSync(join(fakeHome, '.claude', 'skills', 'github-issue-handoff', 'SKILL.md')), true)
    assert.equal(existsSync(join(fakeHome, '.codex', 'skills', 'github-issue-autopilot', 'SKILL.md')), true)
    assert.equal(existsSync(join(fakeHome, '.local', 'bin', 'orca-autopilot')), true)

    // Second call with same version is a fast no-op
    const second = syncBundledSkillsAndCli(fakeRepo, { homeDir: fakeHome })
    assert.equal(second.syncedSkillDirs.length, 0)
    assert.equal(second.installedCliPaths.length, 0)
  } finally {
    rmSync(temp, { recursive: true, force: true })
  }
})

test('classifyAutopilotManagedSession separates Autopilot sessions from manual user sessions', () => {
  const repoPath = '/Users/demo/orca-autopilot'
  const activeRepairRows = [
    {
      node_id: 'n26',
      repository: 'Niall-Young/orca-autopilot',
      issue_number: 26,
      url: 'https://github.com/Niall-Young/orca-autopilot/issues/26',
      title: '[Bug] Fix queue false positives',
      created_at: '2026-12-05T06:00:00Z',
      issue_updated_at: '2026-12-05T06:10:00Z',
      status: 'running',
      attempts: 1,
      summary: null,
      pr_url: null,
      merged_at: null,
      attempt_status: 'running',
      attempt_summary: null,
      orca_worktree_id: 'repo::/Users/demo/workspaces/issue-26',
      worktree_path: '/Users/demo/workspaces/issue-26'
    }
  ]

  // 1. Manual session in primary repo (even mentioning #26 in title) -> null
  assert.equal(
    classifyAutopilotManagedSession({
      agent: {
        terminalId: 'term_manual_1',
        agent: 'antigravity',
        title: '现在这里有2个 PR，顺便看看 #26',
        worktreeId: `repo::${repoPath}`,
        worktreePath: repoPath,
        updatedAt: Date.parse('2026-12-05T07:00:00Z')
      },
      repoPath,
      activeRepairRows
    }),
    null
  )

  // 2. Active repair worker matched by worktree id or path -> repair
  const repairMatch = classifyAutopilotManagedSession({
    agent: {
      terminalId: 'term_repair_26',
      agent: 'antigravity',
      title: 'Repair #26',
      worktreeId: 'repo::/Users/demo/workspaces/issue-26',
      worktreePath: '/Users/demo/workspaces/issue-26'
    },
    repoPath,
    activeRepairRows
  })
  assert.equal(repairMatch?.kind, 'repair')

  // 3. Skill handoff title -> handoff
  const handoffMatch = classifyAutopilotManagedSession({
    agent: {
      terminalId: 'term_handoff_1',
      agent: 'claude',
      title: '请严格按照 github-issue-handoff Skill 提交 Issue',
      worktreePath: repoPath
    },
    repoPath,
    activeRepairRows
  })
  assert.equal(handoffMatch?.kind, 'handoff')

  // 4. Local lock with explicit terminalId matches only that terminal, not another manual session
  const localLock = {
    lockPath: `${repoPath}/.git/autopilot-local-dev.lock.json`,
    title: '本地修复样式',
    terminalId: 'term_local_1',
    agent: 'codex',
    startedAt: '2026-12-05T06:50:00Z'
  }
  assert.equal(
    classifyAutopilotManagedSession({
      agent: {
        terminalId: 'term_local_1',
        agent: 'codex',
        title: '本地修复样式',
        worktreePath: repoPath
      },
      repoPath,
      activeRepairRows,
      localLock
    })?.kind,
    'local'
  )
  assert.equal(
    classifyAutopilotManagedSession({
      agent: {
        terminalId: 'term_other_manual',
        agent: 'codex',
        title: '顺手问个问题',
        worktreePath: repoPath
      },
      repoPath,
      activeRepairRows,
      localLock
    }),
    null
  )
})

test('AgentAttentionStabilityTracker debounces transient waiting/idle/done states and passes permission/blocked immediately', () => {
  const tracker = new AgentAttentionStabilityTracker()
  const t0 = 1_700_000_000_000

  // Working -> brief waiting -> back to working within debounce window => never stable
  assert.equal(
    tracker.evaluate({ sessionKey: 's1', state: 'working', stateSinceMs: t0, nowMs: t0 }).stable,
    false
  )
  const transientWait = tracker.evaluate({
    sessionKey: 's1',
    state: 'waiting',
    stateSinceMs: t0 + 2_000,
    nowMs: t0 + 2_000
  })
  assert.equal(transientWait.stable, false)
  assert.equal(transientWait.remainingMs, TRANSIENT_ATTENTION_DEBOUNCE_MS)

  // Recovers to working before debounce expires -> resets timer
  assert.equal(
    tracker.evaluate({ sessionKey: 's1', state: 'working', stateSinceMs: t0 + 5_000, nowMs: t0 + 5_000 })
      .stable,
    false
  )
  // Enters done -> still suppressed immediately, then becomes stable after debounce window
  assert.equal(
    tracker.evaluate({ sessionKey: 's1', state: 'done', stateSinceMs: t0 + 6_000, nowMs: t0 + 6_000 })
      .stable,
    false
  )
  assert.equal(
    tracker.evaluate({
      sessionKey: 's1',
      state: 'done',
      stateSinceMs: t0 + 6_000,
      nowMs: t0 + 6_000 + TRANSIENT_ATTENTION_DEBOUNCE_MS
    }).stable,
    true
  )

  // Explicit permission and blocked surface immediately even right after working
  assert.equal(
    tracker.evaluate({ sessionKey: 's2', state: 'working', nowMs: t0 }).stable,
    false
  )
  assert.equal(
    tracker.evaluate({ sessionKey: 's2', state: 'permission', nowMs: t0 + 100 }).stable,
    true
  )
  assert.equal(
    tracker.evaluate({ sessionKey: 's2', state: 'blocked', nowMs: t0 + 200 }).stable,
    true
  )

  // Cold-start session already waiting longer than debounceMs surfaces immediately
  assert.equal(
    tracker.evaluate({
      sessionKey: 's3',
      state: 'waiting',
      stateSinceMs: t0 - TRANSIENT_ATTENTION_DEBOUNCE_MS - 1_000,
      nowMs: t0
    }).stable,
    true
  )
})

test('findAutopilotConfigForRepo reads handoff_agent and buildAutopilotInstallArgs preserves or clears it', () => {
  const stateRoot = mkdtempSync(join(tmpdir(), 'autopilot-handoff-cfg-'))
  try {
    const repoDir = join(stateRoot, 'repo1')
    mkdirSync(repoDir, { recursive: true })
    writeFileSync(
      join(repoDir, 'autopilot.json'),
      JSON.stringify({
        schema_version: 3,
        state_db: 'state.sqlite3',
        orca: {
          default_agent: 'codex',
          allowed_agents: ['codex'],
          handoff_agent: 'claude'
        },
        repositories: [
          {
            repository: 'owner/handoff-demo',
            repo_path: '/Users/demo/handoff-demo',
            labels: ['agent-ready']
          }
        ]
      }),
      'utf8'
    )

    const found = findAutopilotConfigForRepo('/Users/demo/handoff-demo', 'owner/handoff-demo', stateRoot)
    assert.equal(found?.defaultAgent, 'codex')
    assert.deepEqual(found?.allowedAgents, ['codex'])
    assert.equal(found?.handoffAgent, 'claude')

    // Omitting handoffAgent preserves existing handoffAgent (e.g. /lite toggle or re-enable)
    const preservedArgs = buildAutopilotInstallArgs({
      adminScript: '/scripts/autopilot_admin.py',
      repoPath: '/Users/demo/handoff-demo',
      defaultAgent: 'codex',
      allowedAgents: ['codex'],
      workerMode: 'lite',
      existing: found
    })
    assert.ok(preservedArgs.includes('--handoff-agent'))
    assert.equal(preservedArgs[preservedArgs.indexOf('--handoff-agent') + 1], 'claude')

    // Explicitly overriding handoffAgent updates the CLI flag
    const updatedArgs = buildAutopilotInstallArgs({
      adminScript: '/scripts/autopilot_admin.py',
      repoPath: '/Users/demo/handoff-demo',
      defaultAgent: 'codex',
      allowedAgents: ['codex'],
      handoffAgent: 'antigravity',
      existing: found
    })
    assert.equal(updatedArgs[updatedArgs.indexOf('--handoff-agent') + 1], 'antigravity')

    // Explicitly passing null clears handoffAgent (follow worktree default)
    const clearedArgs = buildAutopilotInstallArgs({
      adminScript: '/scripts/autopilot_admin.py',
      repoPath: '/Users/demo/handoff-demo',
      defaultAgent: 'codex',
      allowedAgents: ['codex'],
      handoffAgent: null,
      existing: found
    })
    assert.equal(clearedArgs.includes('--handoff-agent'), false)
  } finally {
    rmSync(stateRoot, { recursive: true, force: true })
  }
})

test('parseTerminalChoiceMenu preserves full antigravity Question stem, options, activeIndex, and Write-in flag', () => {
  const raw = [
    '上方的引用卡片里已转为纯文本）。请问「标签都给我干出来了」具体指哪种现象，以及期望效果是什么？',
    '\u001b[33mQuestion\u001b[0m',
    '──────────────────────────────────────────────────────────────────────',
    'Question 1/1: 对照截图没看到露出的原始标签文本（上方 AI 气泡中 `getAllMeditations()` 等为行内代码胶囊，中间 `hello`',
    '上方的引用卡片里已转为纯文本）。请问「标签都给我干出来了」具体指哪种现象，以及期望效果是什么？',
    '',
    '\u001b[34m> 1. 引用回复卡片把原消息的行内代码样式/标签弄丢了（希望保留行内代码等富文本渲染，而不是纯文本）\u001b[0m',
    '  2. 截图贴错或没截到真正露出原始标签（如 XML/Markdown/系统标签）的那条历史回复消息',
    '  3. AI 回复气泡里的行内代码胶囊样式（getAllMeditations() 等）解析/显示异常',
    '  4. 历史消息重开或上下文组装时，回复消息被错误解析出了原始标签文本（如 [回复 1] 或 <context> 等）',
    '  5. Write-in...',
    '',
    '  ↑/↓ Navigate · enter Select · esc Skip',
    'esc to cancel'
  ].join('\n')

  const menu = parseTerminalChoiceMenu(raw)
  assert.ok(menu, 'should parse interactive antigravity Question menu')
  assert.ok(menu.prompt.startsWith('Question 1/1: 对照截图没看到露出的原始标签文本'))
  assert.ok(menu.prompt.includes('具体指哪种现象，以及期望效果是什么？'))
  assert.equal(menu.activeIndex, 0)
  assert.equal(menu.options.length, 5)
  assert.equal(menu.options[0]?.number, 1)
  assert.equal(menu.options[0]?.isCustomInput, false)
  assert.equal(menu.options[4]?.label, 'Write-in...')
  assert.equal(menu.options[4]?.isCustomInput, true)

  const details = extractTerminalQuestionDetails(raw)
  assert.ok(details.choiceMenu)
  assert.ok(details.question.includes('Question 1/1: 对照截图没看到露出的原始标签文本'))
  assert.ok(!details.question.includes('↑/↓ Navigate'))

  // When option 3 is highlighted in terminal
  const movedRaw = raw
    .replace('> 1. ', '  1. ')
    .replace('  3. ', '> 3. ')
  const movedMenu = parseTerminalChoiceMenu(movedRaw)
  assert.equal(movedMenu?.activeIndex, 2)

  // Plain numbered prose without active pointer or navigation hint must NOT be parsed as interactive menu
  const plainProse = [
    '请确认您的期望更接近哪种方案：',
    '1. 默认关闭 Skill 提单',
    '2. 新增第 3 个独立开关',
    '> Auto mode: edits',
    '? for shortcuts'
  ].join('\n')
  assert.equal(parseTerminalChoiceMenu(plainProse), null)
  const plainDetails = extractTerminalQuestionDetails(plainProse)
  assert.equal(plainDetails.choiceMenu, undefined)
  assert.ok(plainDetails.question.includes('1. 默认关闭 Skill 提单'))
})

test('mergeBoardItems distinguishes conflict-group queue waiting from explicit dependency waiting', () => {
  const merged = mergeBoardItems({
    agentQuestions: [],
    ledgerRows: [
      {
        node_id: 'n1',
        repository: 'owner/repo',
        issue_number: 55,
        url: 'https://github.com/owner/repo/issues/55',
        title: '启动器入口改造 A',
        created_at: '2026-12-11T01:00:00Z',
        issue_updated_at: '2026-12-11T01:05:00Z',
        status: 'pr-open',
        attempts: 1,
        summary: null,
        depends_on: '[]',
        conflict_groups: '["launcher-settings"]',
        pr_url: 'https://github.com/owner/repo/pull/64',
        merged_at: null,
        attempt_status: 'pr-open',
        attempt_summary: null
      },
      {
        node_id: 'n2',
        repository: 'owner/repo',
        issue_number: 56,
        url: 'https://github.com/owner/repo/issues/56',
        title: '启动器入口改造 B',
        created_at: '2026-12-11T01:01:00Z',
        issue_updated_at: '2026-12-11T01:02:00Z',
        status: 'queued',
        attempts: 0,
        summary: null,
        depends_on: '[]',
        conflict_groups: '["launcher-settings"]',
        pr_url: null,
        merged_at: null,
        attempt_status: null,
        attempt_summary: null
      },
      {
        node_id: 'n3',
        repository: 'owner/repo',
        issue_number: 57,
        url: 'https://github.com/owner/repo/issues/57',
        title: '依赖 55 的后续任务',
        created_at: '2026-12-11T01:02:00Z',
        issue_updated_at: '2026-12-11T01:03:00Z',
        status: 'queued',
        attempts: 0,
        summary: null,
        depends_on: '[55]',
        conflict_groups: '[]',
        pr_url: null,
        merged_at: null,
        attempt_status: null,
        attempt_summary: null
      }
    ],
    githubIssues: []
  })

  const byNum = new Map(merged.inProgress.map((item) => [item.issueNumber, item]))
  assert.deepEqual(byNum.get(55)?.conflictGroups, ['launcher-settings'])
  assert.equal(byNum.get(55)?.waitingOnGroups, undefined)

  assert.deepEqual(byNum.get(56)?.conflictGroups, ['launcher-settings'])
  assert.deepEqual(byNum.get(56)?.waitingOnGroups, { 'launcher-settings': [55] })
  assert.equal(byNum.get(56)?.waitingOn, undefined)
  assert.ok(
    byNum.get(56)?.statusLabel.includes('launcher-sett') ||
      byNum.get(56)?.statusLabel.includes('同组排队') ||
      byNum.get(56)?.statusLabel.includes('Group queue')
  )

  assert.deepEqual(byNum.get(57)?.waitingOn, [55])
  assert.ok(byNum.get(57)?.statusLabel.includes('#55'))
})

test('readLedgerIssues falls back gracefully when reading legacy v5 SQLite without conflict_groups column', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'ledger-fallback-test-'))
  try {
    const dbPath = join(dir, 'state.sqlite3')
    writeFileSync(dbPath, 'placeholder', 'utf8')
    const queries: string[] = []
    const rows = await readLedgerIssues(dbPath, async (_cmd, args) => {
      const sql = args[args.length - 1] ?? ''
      queries.push(sql)
      if (sql.includes('i.conflict_groups')) {
        return { stdout: '', stderr: 'Parse error: no such column: i.conflict_groups', exitCode: 1 }
      }
      return {
        stdout: JSON.stringify([
          {
            node_id: 'legacy-1',
            repository: 'owner/repo',
            issue_number: 7,
            url: 'https://github.com/owner/repo/issues/7',
            title: 'Legacy v5 issue',
            created_at: '2026-12-11T00:00:00Z',
            issue_updated_at: '2026-12-11T00:00:00Z',
            status: 'queued',
            attempts: 0,
            summary: null,
            depends_on: '[3]',
            pr_url: null,
            merged_at: null,
            attempt_status: null,
            attempt_summary: null
          }
        ]),
        stderr: '',
        exitCode: 0
      }
    })

    assert.equal(queries.length, 2)
    assert.equal(rows.length, 1)
    assert.equal(rows[0]?.issue_number, 7)
    assert.equal(rows[0]?.depends_on, '[3]')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('buildHandoffPrompt instructs checking open issues for overlapping hotspot conflict groups', () => {
  const prompt = buildHandoffPrompt({
    repoPath: '/Users/demo/project',
    repository: 'owner/repo',
    kind: 'feature',
    title: '新增启动器快捷键设置',
    autopilotInstalled: true
  })
  assert.equal(prompt.includes('Conflict Group'), true)
  assert.equal(prompt.includes('Depends on'), true)
})

test('publish-pending stays in inProgress holding conflict group lock, and daemon alerts surface circuit breaker and stashed drafts', () => {
  const alerts = buildSystemHealthAlerts({
    repository: 'owner/repo',
    autopilotInstalled: true,
    batchCircuitBreaker: {
      active: true,
      consecutiveFailures: 3,
      threshold: 3,
      trippedAt: '2026-12-11T03:00:00Z',
      summary: 'Paused after 3 consecutive failures'
    },
    autoStash: {
      status: 'restore-conflict',
      branch: 'main',
      stashRef: 'stash@{0}',
      updatedAt: '2026-12-11T04:00:00Z'
    },
    branchSync: {
      branch: 'main',
      ahead: 1,
      behind: 0,
      hasConflict: false,
      dirty: false,
      daemonState: { status: 'sync-pr-open' }
    },
    ledgerRows: [],
    githubIssues: []
  })
  assert.equal(alerts.some((a) => a.id === 'alert-batch-circuit-breaker'), true)
  assert.equal(alerts.some((a) => a.id === 'alert-auto-stash-conflict'), true)
  assert.equal(alerts.some((a) => a.id === 'alert-branch-diverged'), false)

  const merged = mergeBoardItems({
    ledgerRows: [
      {
        node_id: 'N_pub',
        repository: 'owner/repo',
        issue_number: 61,
        url: 'https://github.com/owner/repo/issues/61',
        title: 'Offline verified feature',
        created_at: '2026-12-11T01:00:00Z',
        issue_updated_at: '2026-12-11T01:10:00Z',
        status: 'publish-pending',
        attempts: 1,
        summary: 'waiting for network',
        conflict_groups: '["orca-plugin/src"]',
        pr_url: null,
        merged_at: null,
        attempt_status: 'publish-pending',
        attempt_summary: 'waiting for network'
      },
      {
        node_id: 'N_next',
        repository: 'owner/repo',
        issue_number: 62,
        url: 'https://github.com/owner/repo/issues/62',
        title: 'Queued feature on same module',
        created_at: '2026-12-11T01:05:00Z',
        issue_updated_at: '2026-12-11T01:05:00Z',
        status: 'queued',
        attempts: 0,
        summary: null,
        conflict_groups: '["orca-plugin/src"]',
        pr_url: null,
        merged_at: null,
        attempt_status: null,
        attempt_summary: null
      }
    ],
    githubIssues: [],
    agentQuestions: [],
    publication: 'auto-merge'
  })
  assert.equal(merged.needsYou.length, 0)
  assert.equal(merged.inProgress.length, 2)
  const byNum = new Map(merged.inProgress.map((item) => [item.issueNumber, item]))
  assert.ok(
    byNum.get(61)?.statusLabel.includes('网络') ||
      byNum.get(61)?.statusLabel.includes('network') ||
      byNum.get(61)?.statusLabel.includes('red')
  )
  assert.deepEqual(byNum.get(62)?.waitingOnGroups, { 'orca-plugin/src': [61] })
})

test('createAgentReadyIssue deduplicates identical open issues and infers conflict groups from repo paths', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'direct-issue-test-'))
  try {
    mkdirSync(join(dir, 'src', 'auth'), { recursive: true })
    writeFileSync(join(dir, 'src', 'auth', 'login.ts'), 'export const x = 1\n', 'utf8')

    const groups = inferRepoPathConflictGroups(dir, '修复 src/auth/login.ts 登录超时')
    assert.deepEqual(groups, ['src/auth'])

    const createdBodies: string[] = []
    const first = await createAgentReadyIssue(
      {
        repoPath: dir,
        kind: 'bug',
        title: '修复 src/auth/login.ts 登录超时',
        followUpOf: 19
      },
      async (_cmd, args) => {
        if (args[0] === 'issue' && args[1] === 'list') {
          return { stdout: '[]', stderr: '', exitCode: 0 }
        }
        if (args[0] === 'label' && args[1] === 'create') {
          return { stdout: '', stderr: '', exitCode: 0 }
        }
        if (args[0] === 'issue' && args[1] === 'create') {
          const bodyIdx = args.indexOf('--body')
          if (bodyIdx >= 0) createdBodies.push(args[bodyIdx + 1] || '')
          return {
            stdout: 'https://github.com/owner/repo/issues/25\n',
            stderr: '',
            exitCode: 0
          }
        }
        return { stdout: '', stderr: '', exitCode: 0 }
      }
    )
    assert.equal(first.issueNumber, 25)
    assert.equal(createdBodies.length, 1)
    assert.ok(createdBodies[0]?.includes('src/auth'))
    assert.ok(createdBodies[0]?.includes('#19'))

    let createCalled = false
    const duplicate = await createAgentReadyIssue(
      {
        repoPath: dir,
        kind: 'bug',
        title: '修复 src/auth/login.ts 登录超时'
      },
      async (_cmd, args) => {
        if (args[0] === 'issue' && args[1] === 'list') {
          return {
            stdout: JSON.stringify([
              {
                number: 25,
                title: '修复 src/auth/login.ts 登录超时',
                url: 'https://github.com/owner/repo/issues/25'
              }
            ]),
            stderr: '',
            exitCode: 0
          }
        }
        if (args[0] === 'issue' && args[1] === 'create') {
          createCalled = true
        }
        return { stdout: '', stderr: '', exitCode: 0 }
      }
    )
    assert.equal(createCalled, false)
    assert.equal(duplicate.issueNumber, 25)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
