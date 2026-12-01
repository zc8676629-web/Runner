export const priorities = ['不指定', '不重要', '次要', '主要', '严重'];
export const submissionStates = [
  { value: 'todo', label: '待办' },
  { value: 'accepted', label: '已验收' },
] as const;
export type SubmissionState = (typeof submissionStates)[number]['value'];
// 读取本机项目接口和安全渲染 Markdown 图片，供项目、清单与草稿页面复用。
import MarkdownIt from 'markdown-it';

export type DraftFields = {
  title: string;
  body: string;
  assignee: string;
  priority: number | null;
};
export type ProjectMember = { id: string; name: string };
export type RequirementEvidence = { document: string; section: string; text: string };
export type Bug = {
  id: string;
  project: string;
  number: number;
  revision: number;
  saved: boolean;
  declined: boolean;
  needs_review?: boolean;
  draft: DraftFields;
  source?: {
    task?: string;
    queue?: string;
    finding?: string;
    case?: string;
    runner_record?: string;
  };
  diagnostics: {
    object_name?: string;
    object_url?: string;
    observed_at?: string;
    expected_source?: string;
    evidence_source?: string;
    record_path?: string;
    reference_version?: string;
    requirement_evidence?: RequirementEvidence[];
  };
  phase: string | null;
  issue_id: number | null;
  error: string | null;
  updated: string;
};
export type GiteeConfig = {
  schemaVersion: number;
  enterpriseId: number;
  programId: number;
  issueTypeId: number;
  parentUrl: string;
  credential: { env?: string; keychainService?: string; keychainAccount?: string };
};
export type Issue = {
  id: number;
  number: string;
  list_number: number;
  url: string;
  title: string;
  body: string;
  state: string;
  state_id?: number | null;
  issue_type_id?: number | null;
  assignee: string;
  tracking: { state?: string; owner?: string };
  description_draft?: { base_body: string; body: string; revision: string } | null;
  state_draft?: { base: number; state: { id: number; label: string }; revision: string } | null;
  comments?: { id: number; author: string; body: string; created_at: string | null }[];
  in_parent?: boolean;
};
export type Project = {
  id: string;
  name: string;
  product: string;
  environment: string;
  config: Partial<GiteeConfig>;
  pending_parent_url?: string | null;
  template: string;
  template_version: number;
  synced_at: string | null;
  event_version?: number;
  casebook?: string | null;
  report?: string | null;
};
export type ProjectDetail = Project & {
  bugs: Bug[];
  issues: Issue[];
  bug_notes: Record<number, string>;
  bug_recycle: Record<number, string>;
};
export type Queue = {
  id: string;
  name: string;
  title: string;
  status: string;
  source: string;
  tasks: { status: string; blocked_by?: string[]; waiting_for?: string[] }[];
};
export type CaseOutcome = 'PASS' | 'FAIL' | 'BLOCKED' | 'INCOMPLETE' | 'NOT_TESTED';
export type BatchCaseResults = {
  batch: string;
  title: string;
  snapshot: string;
  counts: Record<CaseOutcome, number>;
  excluded: number;
  rows: { id: string; code: string; title: string; current: string; outcome: CaseOutcome }[];
};
export type TaskRef = { queue: string; task: string; finding?: string; title?: string };
export type SubmitPreview = {
  title: string;
  parent: string;
  assignee: string;
  priority: number;
  submission_state: { id: number; label: string } | null;
  image_count: number;
  revision: number;
  confirmation: string;
};

export async function api<T>(url: string, method = 'GET', params?: object | Blob): Promise<T> {
  const isFile = params instanceof Blob;
  const response = await fetch(url, {
    method,
    headers: params && !isFile ? { 'Content-Type': 'application/json' } : undefined,
    body: params && (isFile ? params : JSON.stringify(params)),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '请求失败，请稍后重试');
  return data;
}

/** 按保存版本准备截图、正文和目标状态，再用同一组选项提交并回读。 */
export async function submitSavedBug(
  endpoint: string,
  revision: number,
  reference_version: string,
  assignment: { assignee: string; priority: number | null },
  submission_state: SubmissionState,
) {
  const payload = { revision, reference_version, assignment, submission_state };
  const preview = await api<SubmitPreview>(endpoint + '/prepare', 'POST', payload);
  return api<Bug>(endpoint + '/submit', 'POST', {
    ...payload,
    confirmation: preview.confirmation,
    confirmed: true,
  });
}

const markdown = new MarkdownIt({ html: false, breaks: true });
export type ImageRegion = {
  x: number;
  y: number;
  width: number;
  height: number;
  shape: 'rectangle' | 'ellipse' | 'line' | 'arrow';
  stroke: 2 | 4 | 8;
};

export function readableImage(source: string, project: string) {
  const asset = source.match(/^runner-asset:([a-f0-9]{64})$/);
  if (asset && project) return `/api/projects/${project}/assets/${asset[1]}`;
  if (/^https:\/\/foruda\.gitee\.com\/images\/[^?#]+$/.test(source)) return source;
  return '';
}

markdown.renderer.rules.image = (tokens, index, options, env, renderer) => {
  const token = tokens[index]!;
  const source = readableImage(token.attrGet('src') || '', env.project);
  if (!source) return `<span>${markdown.utils.escapeHtml('图片待补 · ' + token.content)}</span>`;
  token.attrSet('src', source);
  token.attrSet('loading', 'lazy');
  token.attrSet('alt', token.content);
  token.attrSet('class', 'previewable-image');
  token.attrSet('tabindex', '0');
  token.attrSet('role', 'button');
  token.attrSet('aria-label', '查看大图 · ' + (token.content || '现场截图'));
  return renderer.renderToken(tokens, index, options);
};
markdown.renderer.rules.link_open = (tokens, index, options, _env, renderer) => {
  const token = tokens[index]!;
  token.attrSet('target', '_blank');
  token.attrSet('rel', 'noopener noreferrer');
  return renderer.renderToken(tokens, index, options);
};

export function renderMarkdown(source: string, project: string): string {
  return markdown.render(source, { project });
}
