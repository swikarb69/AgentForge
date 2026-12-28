import { useMemo, useState } from 'react';
import { Check, Copy, FileDiff } from 'lucide-react';

interface DiffLine {
  lineNumber: number;
  text: string;
  kind: 'add' | 'del' | 'hunk' | 'header' | 'context';
}

interface ParsedDiffFile {
  path: string;
  lines: DiffLine[];
}

function parseUnifiedDiff(patchContent: string): ParsedDiffFile[] {
  const rawLines = patchContent.replace(/\r\n/g, '\n').split('\n');
  const files: ParsedDiffFile[] = [];
  let currentFile: ParsedDiffFile | null = null;
  let lineCounter = 0;

  for (const line of rawLines) {
    lineCounter += 1;
    if (line.startsWith('diff --git ')) {
      const parts = line.split(' ');
      const bPath = parts[3]?.replace(/^b\//, '') ?? `patch-file-${files.length + 1}`;
      currentFile = { path: bPath, lines: [] };
      files.push(currentFile);
      currentFile.lines.push({ lineNumber: lineCounter, text: line, kind: 'header' });
      continue;
    }

    if (!currentFile && line.startsWith('+++ ')) {
      const candidatePath = line.slice(4).trim().replace(/^b\//, '');
      currentFile = { path: candidatePath || 'patch.diff', lines: [] };
      files.push(currentFile);
    }

    if (!currentFile) {
      currentFile = { path: 'unified.diff', lines: [] };
      files.push(currentFile);
    }

    let kind: DiffLine['kind'] = 'context';
    if (line.startsWith('--- ') || line.startsWith('+++ ') || line.startsWith('index ')) {
      kind = 'header';
    } else if (line.startsWith('@@')) {
      kind = 'hunk';
    } else if (line.startsWith('+')) {
      kind = 'add';
    } else if (line.startsWith('-')) {
      kind = 'del';
    }

    currentFile.lines.push({ lineNumber: lineCounter, text: line, kind });
  }

  return files;
}

const LINE_STYLE_MAP: Record<DiffLine['kind'], string> = {
  add: 'bg-emerald-50 text-emerald-900 dark:bg-emerald-950/50 dark:text-emerald-200',
  del: 'bg-rose-50 text-rose-900 dark:bg-rose-950/50 dark:text-rose-200',
  hunk: 'bg-indigo-50 text-indigo-800 dark:bg-indigo-950/60 dark:text-indigo-300',
  header: 'bg-slate-100 text-slate-700 font-semibold dark:bg-slate-800/80 dark:text-slate-300',
  context: 'text-slate-800 dark:text-slate-200',
};

export function DiffViewer({
  patchContent,
  patchSha256,
  authorizedFiles,
}: {
  patchContent: string;
  patchSha256: string;
  authorizedFiles?: string[];
}) {
  const [copied, setCopied] = useState(false);
  const parsedFiles = useMemo(() => parseUnifiedDiff(patchContent), [patchContent]);

  async function handleCopyHash() {
    if (!navigator.clipboard) {
      return;
    }
    try {
      await navigator.clipboard.writeText(patchSha256);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard write unavailable in restricted browser contexts.
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-slate-50 p-3 dark:border-slate-800 dark:bg-slate-900/80">
        <div className="min-w-0">
          <div className="text-xs font-medium text-slate-500 dark:text-slate-400">
            Cryptographic Patch SHA-256 Digest
          </div>
          <code className="block break-all font-mono text-xs text-slate-900 dark:text-slate-100">
            {patchSha256}
          </code>
        </div>
        <button
          type="button"
          onClick={() => void handleCopyHash()}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
        >
          {copied ? (
            <>
              <Check className="h-3.5 w-3.5 text-emerald-600" aria-hidden="true" />
              Copied
            </>
          ) : (
            <>
              <Copy className="h-3.5 w-3.5" aria-hidden="true" />
              Copy SHA-256
            </>
          )}
        </button>
      </div>

      {authorizedFiles && authorizedFiles.length > 0 ? (
        <div className="rounded-xl border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900">
          <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            Authorized Scope ({authorizedFiles.length})
          </div>
          <ul className="mt-2 flex flex-wrap gap-2">
            {authorizedFiles.map((filePath) => (
              <li
                key={filePath}
                className="rounded-md border border-slate-200 bg-slate-50 px-2 py-0.5 font-mono text-xs text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300"
              >
                {filePath}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {parsedFiles.map((file) => (
        <section
          key={file.path}
          aria-label={`Diff for ${file.path}`}
          className="overflow-hidden rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900"
        >
          <header className="flex items-center gap-2 border-b border-slate-200 bg-slate-50 px-4 py-2 dark:border-slate-800 dark:bg-slate-800/70">
            <FileDiff className="h-4 w-4 text-indigo-600 dark:text-indigo-400" aria-hidden="true" />
            <span className="font-mono text-xs font-semibold text-slate-800 dark:text-slate-200">
              {file.path}
            </span>
          </header>
          <div className="table-scroll-region" tabIndex={0}>
            <pre className="m-0 py-2 font-mono text-xs leading-5">
              {file.lines.map((entry) => (
                <div
                  key={entry.lineNumber}
                  className={`flex min-w-max px-3 whitespace-pre ${LINE_STYLE_MAP[entry.kind]}`}
                >
                  <span className="mr-4 inline-block w-9 select-none text-right text-slate-400 dark:text-slate-500">
                    {entry.lineNumber}
                  </span>
                  <span>{entry.text}</span>
                </div>
              ))}
            </pre>
          </div>
        </section>
      ))}
    </div>
  );
}
