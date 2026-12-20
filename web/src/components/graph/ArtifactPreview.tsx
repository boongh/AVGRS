import { useEffect, useState } from 'react';
import {
  Check,
  Copy,
  Download,
  Eye,
  EyeOff,
  FileCode2,
  FileText,
  Package,
} from 'lucide-react';
import { ApiError, type ArtifactDownloadResult } from '../../api/client';
import type { ArtifactRef } from '../../api/types';
import { useConnection } from '../../state/connection';
import { formatBytes, shortHash } from './formatters';

export interface ArtifactPreviewProps {
  artifact: ArtifactRef;
  category: 'input' | 'output';
}

const MAX_INLINE_PREVIEW_BYTES = 512 * 1024; // 512 KiB safety cap

function isJsonType(mediaType: string): boolean {
  const lower = mediaType.toLowerCase();
  return lower.includes('application/json') || lower.endsWith('+json');
}

function isMarkdownType(mediaType: string): boolean {
  const lower = mediaType.toLowerCase();
  return lower.includes('text/markdown') || lower.includes('text/x-markdown');
}

function isImageType(mediaType: string): boolean {
  return mediaType.toLowerCase().startsWith('image/');
}

function isTextOrCodeType(mediaType: string): boolean {
  const lower = mediaType.toLowerCase();
  return (
    lower.startsWith('text/') ||
    isJsonType(lower) ||
    lower.includes('javascript') ||
    lower.includes('typescript') ||
    lower.includes('python') ||
    lower.includes('yaml') ||
    lower.includes('xml') ||
    lower.includes('toml')
  );
}

function extensionForMediaType(mediaType: string): string {
  const lower = mediaType.toLowerCase();
  if (lower.includes('json')) return 'json';
  if (lower.includes('python')) return 'py';
  if (lower.includes('markdown')) return 'md';
  if (lower.includes('gzip')) return 'tar.gz';
  if (lower.includes('csv')) return 'csv';
  if (lower.includes('png')) return 'png';
  if (lower.includes('jpeg')) return 'jpg';
  if (lower.startsWith('text/')) return 'txt';
  return 'bin';
}

/**
 * Lightweight, safe Markdown renderer using React elements (never dangerouslySetInnerHTML).
 */
function SafeMarkdownView({ content }: { content: string }) {
  const lines = content.split(/\r?\n/);
  const blocks: React.ReactNode[] = [];
  let inCodeFence = false;
  let codeLines: string[] = [];
  let listItems: string[] = [];

  const flushList = (key: string) => {
    if (listItems.length === 0) return;
    blocks.push(
      <ul key={key}>
        {listItems.map((item, i) => (
          <li key={i}>{item}</li>
        ))}
      </ul>,
    );
    listItems = [];
  };

  lines.forEach((line, idx) => {
    if (line.trimStart().startsWith('```')) {
      flushList(`ul-${idx}`);
      if (inCodeFence) {
        blocks.push(
          <pre key={`code-${idx}`} className="code-block" style={{ margin: '8px 0' }}>
            {codeLines.join('\n')}
          </pre>,
        );
        codeLines = [];
        inCodeFence = false;
      } else {
        inCodeFence = true;
      }
      return;
    }

    if (inCodeFence) {
      codeLines.push(line);
      return;
    }

    const bulletMatch = line.match(/^\s*[-*]\s+(.*)$/);
    if (bulletMatch && bulletMatch[1] !== undefined) {
      listItems.push(bulletMatch[1]);
      return;
    }
    flushList(`ul-pre-${idx}`);

    if (line.startsWith('### ')) {
      blocks.push(<h3 key={`h3-${idx}`}>{line.slice(4)}</h3>);
    } else if (line.startsWith('## ')) {
      blocks.push(<h2 key={`h2-${idx}`}>{line.slice(3)}</h2>);
    } else if (line.startsWith('# ')) {
      blocks.push(<h1 key={`h1-${idx}`}>{line.slice(2)}</h1>);
    } else if (line.trim().length > 0) {
      blocks.push(<p key={`p-${idx}`}>{line}</p>);
    }
  });

  flushList('ul-end');
  if (inCodeFence && codeLines.length > 0) {
    blocks.push(
      <pre key="code-end" className="code-block">
        {codeLines.join('\n')}
      </pre>,
    );
  }

  return <div className="md-preview">{blocks}</div>;
}

export function ArtifactPreview({ artifact, category }: ArtifactPreviewProps) {
  const { client } = useConnection();
  const [expanded, setExpanded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<ArtifactDownloadResult | null>(null);
  const [textContent, setTextContent] = useState<string | null>(null);
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    return () => {
      if (imageUrl) URL.revokeObjectURL(imageUrl);
    };
  }, [imageUrl]);

  const effectiveMediaType = result?.contentType || artifact.media_type;
  const previewable =
    (isTextOrCodeType(artifact.media_type) || isImageType(artifact.media_type)) &&
    artifact.size_bytes <= MAX_INLINE_PREVIEW_BYTES;

  const fetchArtifact = async (): Promise<ArtifactDownloadResult | null> => {
    if (result) return result;
    setLoading(true);
    setError(null);
    try {
      const downloaded = await client.downloadArtifact(artifact.sha256);
      setResult(downloaded);
      const mime = downloaded.contentType || artifact.media_type;
      if (isImageType(mime)) {
        const url = URL.createObjectURL(downloaded.blob);
        setImageUrl(url);
      } else if (isTextOrCodeType(mime)) {
        const raw = await downloaded.text();
        setTextContent(raw);
      }
      return downloaded;
    } catch (err) {
      if (err instanceof ApiError) {
        setError(`${err.code}: ${err.message}`);
      } else if (err instanceof Error) {
        setError(err.message);
      } else {
        setError('Failed to fetch artifact');
      }
      return null;
    } finally {
      setLoading(false);
    }
  };

  const handleTogglePreview = async () => {
    if (expanded) {
      setExpanded(false);
      return;
    }
    setExpanded(true);
    if (!result && previewable) {
      await fetchArtifact();
    }
  };

  const handleDownload = async () => {
    const dl = await fetchArtifact();
    if (!dl) return;
    const url = URL.createObjectURL(dl.blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${artifact.slot}-${artifact.sha256.slice(0, 8)}.${extensionForMediaType(
      dl.contentType || artifact.media_type,
    )}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  const handleCopySha = () => {
    void navigator.clipboard?.writeText(artifact.sha256).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    });
  };

  const renderPreviewBody = () => {
    if (loading) {
      return (
        <p className="text-muted" style={{ margin: 0, fontSize: 12.5 }}>
          Fetching artifact payload
        </p>
      );
    }
    if (error) {
      return <div className="banner banner-error">{error}</div>;
    }
    if (!previewable) {
      return (
        <div className="text-secondary" style={{ fontSize: 12.5 }}>
          Binary or large artifact ({artifact.media_type}, {formatBytes(artifact.size_bytes)}).
          Use Download raw to inspect locally.
        </div>
      );
    }
    if (imageUrl && isImageType(effectiveMediaType)) {
      return (
        <img
          src={imageUrl}
          alt={`Artifact ${artifact.slot}`}
          style={{ maxWidth: '100%', maxHeight: 280, borderRadius: 4, display: 'block' }}
        />
      );
    }
    if (textContent === null) return null;

    if (isJsonType(effectiveMediaType)) {
      let formatted = textContent;
      try {
        formatted = JSON.stringify(JSON.parse(textContent), null, 2);
      } catch {
        // Show raw text if invalid JSON
      }
      return <pre className="code-block">{formatted}</pre>;
    }

    if (isMarkdownType(effectiveMediaType)) {
      return <SafeMarkdownView content={textContent} />;
    }

    const lines = textContent.split(/\r?\n/);
    return (
      <div className="code-lines">
        {lines.map((line, i) => (
          <div key={i} className="code-line">
            <span className="code-line-num">{i + 1}</span>
            <span className="code-line-text">{line || ' '}</span>
          </div>
        ))}
      </div>
    );
  };

  return (
    <div className="artifact-card">
      <div className="artifact-card-head">
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
          {isTextOrCodeType(artifact.media_type) ? (
            isMarkdownType(artifact.media_type) ? (
              <FileText size={15} strokeWidth={1.5} className="text-secondary" />
            ) : (
              <FileCode2 size={15} strokeWidth={1.5} className="text-secondary" />
            )
          ) : (
            <Package size={15} strokeWidth={1.5} className="text-secondary" />
          )}
          <div style={{ minWidth: 0 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
              <span className="mono" style={{ fontSize: 12.5, fontWeight: 500 }}>
                {artifact.slot}
              </span>
              <span className="badge">{category}</span>
            </div>
            <div className="mono text-muted" style={{ fontSize: 11.5 }}>
              {artifact.media_type} ({formatBytes(artifact.size_bytes)})
            </div>
          </div>
        </div>

        <div className="toolbar-group" style={{ gap: 4 }}>
          <button
            type="button"
            className="btn btn-ghost btn-xs mono"
            onClick={handleCopySha}
            title={artifact.sha256}
          >
            {copied ? <Check size={12} strokeWidth={1.5} /> : <Copy size={12} strokeWidth={1.5} />}
            <span>{shortHash(artifact.sha256)}</span>
          </button>

          {previewable ? (
            <button
              type="button"
              className="btn btn-xs"
              onClick={() => void handleTogglePreview()}
            >
              {expanded ? (
                <>
                  <EyeOff size={12} strokeWidth={1.5} />
                  <span>Hide</span>
                </>
              ) : (
                <>
                  <Eye size={12} strokeWidth={1.5} />
                  <span>Preview</span>
                </>
              )}
            </button>
          ) : null}

          <button
            type="button"
            className="btn btn-xs"
            onClick={() => void handleDownload()}
            disabled={loading}
          >
            <Download size={12} strokeWidth={1.5} />
            <span>Raw</span>
          </button>
        </div>
      </div>

      {expanded ? <div className="artifact-preview-body">{renderPreviewBody()}</div> : null}
    </div>
  );
}
