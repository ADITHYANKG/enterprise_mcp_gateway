import { useMemo, useState } from "react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";

import { useAuth } from "../auth/AuthContext";
import {
  Badge,
  Button,
  Card,
  DescriptionList,
  Drawer,
  Empty,
  ErrorBanner,
  Field,
  Input,
  inputClass,
  JsonBlock,
  PageHeader,
  Pagination,
  Spinner,
  StatusBadge,
  tdClass,
  thClass,
  useToast,
} from "../components/ui";
import { formatDate, formatMs } from "../lib/format";
import { useDebounced, useQuery } from "../lib/hooks";
import {
  buildArguments,
  fieldsFromSchema,
  initialValues,
  parseRawArguments,
} from "../lib/schemaForm";
import type { FieldValues, SchemaField } from "../lib/schemaForm";
import { api, errorMessage } from "../services/api";
import type { JsonObject, McpServer, Prompt, Resource, Tool, ToolExecuteResponse } from "../types/api";

const PAGE_SIZE = 25;

function SchemaInput({
  field,
  value,
  error,
  onChange,
}: {
  field: SchemaField;
  value: string | boolean;
  error?: string;
  onChange: (value: string | boolean) => void;
}) {
  const label = `${field.name}${field.required ? " *" : ""}`;
  if (field.kind === "boolean") {
    return (
      <div>
        <label className="flex items-center gap-2 text-sm text-slate-700">
          <input type="checkbox" checked={value === true} onChange={(e) => onChange(e.target.checked)} />
          <span className="font-medium">{label}</span>
        </label>
        {field.description && <p className="mt-1 text-xs text-slate-500">{field.description}</p>}
      </div>
    );
  }
  const text = typeof value === "string" ? value : "";
  return (
    <Field label={`${label} (${field.kind})`} hint={field.description} error={error}>
      {field.kind === "enum" ? (
        <select className={inputClass} value={text} onChange={(e) => onChange(e.target.value)}>
          <option value="">—</option>
          {field.enumValues?.map((v) => (
            <option key={String(v)} value={String(v)}>
              {String(v)}
            </option>
          ))}
        </select>
      ) : field.kind === "json" ? (
        <textarea
          className={`${inputClass} font-mono`}
          rows={3}
          placeholder="JSON value"
          value={text}
          onChange={(e) => onChange(e.target.value)}
        />
      ) : (
        <Input
          type={field.kind === "string" ? "text" : "number"}
          step={field.kind === "integer" ? 1 : "any"}
          value={text}
          onChange={(e) => onChange(e.target.value)}
        />
      )}
    </Field>
  );
}

function ExecutePanel({ tool }: { tool: Tool }) {
  const fields = useMemo(() => fieldsFromSchema(tool.input_schema), [tool.input_schema]);
  const [mode, setMode] = useState<"form" | "json">(fields ? "form" : "json");
  const [values, setValues] = useState<FieldValues>(() => initialValues(fields ?? []));
  const [raw, setRaw] = useState("{}");
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [details, setDetails] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [response, setResponse] = useState<ToolExecuteResponse | null>(null);

  async function execute() {
    setError(null);
    setDetails(null);
    setResponse(null);
    let args: JsonObject;
    if (mode === "form" && fields) {
      const built = buildArguments(fields, values);
      setFieldErrors(built.errors);
      if (Object.keys(built.errors).length > 0) return;
      args = built.arguments;
    } else {
      const parsed = parseRawArguments(raw);
      if (!parsed.arguments) {
        setError(parsed.error ?? "Invalid JSON");
        return;
      }
      args = parsed.arguments;
    }
    setBusy(true);
    try {
      setResponse(await api.executeTool(tool.id, args));
    } catch (e) {
      setError(errorMessage(e));
      if (e && typeof e === "object" && "details" in e) setDetails((e as { details: unknown }).details);
    } finally {
      setBusy(false);
    }
  }

  if (!tool.can_execute) {
    return (
      <div className="rounded-md border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
        You cannot execute this tool: {tool.access_reason}
      </div>
    );
  }

  const result = response?.result;
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-slate-800">Execute</h3>
        {fields && (
          <div className="flex gap-1">
            <Button small variant={mode === "form" ? "primary" : "secondary"} onClick={() => setMode("form")}>
              Form
            </Button>
            <Button small variant={mode === "json" ? "primary" : "secondary"} onClick={() => setMode("json")}>
              Raw JSON
            </Button>
          </div>
        )}
      </div>
      {tool.requires_approval && (
        <div className="rounded-md border border-amber-200 bg-amber-50 px-4 py-2 text-sm text-amber-900">
          This tool requires approval. Submitting creates an approval request; nothing runs until an
          approver accepts it.
        </div>
      )}
      {mode === "form" && fields ? (
        fields.length === 0 ? (
          <p className="text-sm text-slate-500">This tool takes no arguments.</p>
        ) : (
          <div className="space-y-3">
            {fields.map((field) => (
              <SchemaInput
                key={field.name}
                field={field}
                value={values[field.name] ?? ""}
                error={fieldErrors[field.name]}
                onChange={(v) => setValues((current) => ({ ...current, [field.name]: v }))}
              />
            ))}
          </div>
        )
      ) : (
        <Field label="Arguments (JSON object)">
          <textarea
            className={`${inputClass} font-mono`}
            rows={8}
            spellCheck={false}
            value={raw}
            onChange={(e) => setRaw(e.target.value)}
          />
        </Field>
      )}
      <Button variant="primary" disabled={busy} onClick={() => void execute()}>
        {busy ? "Running…" : tool.requires_approval ? "Request approval" : "Execute"}
      </Button>
      {error && <ErrorBanner message={error} />}
      {details !== null && details !== undefined && <JsonBlock value={details} maxHeight="10rem" />}
      {response?.outcome === "approval_required" && (
        <div className="rounded-md border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
          <div className="font-medium">Approval required</div>
          <div className="mt-1">
            The operation was not executed. Request{" "}
            <span className="font-mono text-xs">{response.approval_request_id}</span> is waiting in the{" "}
            <Link className="underline" to="/approvals">
              Approval Center
            </Link>
            .
          </div>
        </div>
      )}
      {result && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <StatusBadge status={result.status} />
            <span className="text-slate-500">{formatMs(result.duration_ms)}</span>
            {result.truncated && <Badge tone="amber">truncated</Badge>}
            <span className="font-mono text-xs text-slate-400">{result.execution_id}</span>
          </div>
          {result.error && <ErrorBanner message={result.error} />}
          {result.content.map((block, index) =>
            block.type === "text" && typeof block.text === "string" ? (
              <JsonBlock key={index} value={block.text} />
            ) : (
              <JsonBlock key={index} value={block} />
            ),
          )}
          {result.structured_content && (
            <>
              <div className="text-xs font-medium text-slate-500">Structured content</div>
              <JsonBlock value={result.structured_content} />
            </>
          )}
        </div>
      )}
    </div>
  );
}

function ToolDrawer({
  tool,
  onClose,
  onUpdated,
}: {
  tool: Tool;
  onClose: () => void;
  onUpdated: (tool: Tool) => void;
}) {
  const { can } = useAuth();
  const toast = useToast();
  const [busy, setBusy] = useState(false);

  async function update(body: { enabled?: boolean; requires_approval?: boolean }) {
    setBusy(true);
    try {
      onUpdated(await api.updateTool(tool.id, body));
      toast.success("Tool updated");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Drawer title={`${tool.server_name} / ${tool.name}`} onClose={onClose}>
      <div className="flex flex-wrap gap-2">
        <Badge tone={tool.enabled ? "green" : "slate"}>{tool.enabled ? "enabled" : "disabled"}</Badge>
        {!tool.is_available && <Badge tone="red">no longer offered by server</Badge>}
        {tool.requires_approval && <Badge tone="amber">requires approval</Badge>}
        {!tool.server_enabled && <Badge tone="slate">server disabled</Badge>}
        <Badge tone={tool.can_execute ? "green" : "slate"}>
          {tool.can_execute ? "you can execute" : "no access"}
        </Badge>
      </div>
      <p className="whitespace-pre-wrap text-sm text-slate-700">{tool.description || "No description."}</p>
      <DescriptionList
        items={[
          ["Title", tool.title ?? "—"],
          ["Agent alias", <span key="a" className="font-mono text-xs">{tool.alias}</span>],
          ["Access", tool.access_reason],
          ["Last seen", formatDate(tool.last_seen_at)],
          ["Definition changed", formatDate(tool.definition_changed_at)],
        ]}
      />
      {can("tools:manage") && (
        <div className="flex flex-wrap gap-2 rounded-md border border-slate-200 bg-slate-50 p-3">
          <Button small disabled={busy} onClick={() => void update({ enabled: !tool.enabled })}>
            {tool.enabled ? "Disable tool" : "Enable tool"}
          </Button>
          <Button
            small
            disabled={busy}
            onClick={() => void update({ requires_approval: !tool.requires_approval })}
          >
            {tool.requires_approval ? "Remove approval requirement" : "Require approval"}
          </Button>
        </div>
      )}
      <div>
        <h3 className="mb-2 text-sm font-semibold text-slate-800">Input schema</h3>
        <JsonBlock value={tool.input_schema} maxHeight="14rem" />
      </div>
      {Object.keys(tool.annotations).length > 0 && (
        <div>
          <h3 className="mb-2 text-sm font-semibold text-slate-800">Annotations</h3>
          <JsonBlock value={tool.annotations} maxHeight="8rem" />
        </div>
      )}
      {can("tools:execute") && <ExecutePanel key={tool.id} tool={tool} />}
    </Drawer>
  );
}

function ServerFilter({
  servers,
  value,
  onChange,
}: {
  servers: McpServer[];
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <select className={`${inputClass} max-w-56`} value={value} onChange={(e) => onChange(e.target.value)}>
      <option value="">All servers</option>
      {servers.map((s) => (
        <option key={s.id} value={s.id}>
          {s.name}
        </option>
      ))}
    </select>
  );
}

function ToolsTab({ servers }: { servers: McpServer[] }) {
  const [search, setSearch] = useState("");
  const [serverId, setServerId] = useState("");
  const [availability, setAvailability] = useState<"available" | "all">("available");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<Tool | null>(null);
  const debounced = useDebounced(search);
  const tools = useQuery(
    (signal) =>
      api.tools(
        {
          search: debounced.trim() || undefined,
          server_id: serverId || undefined,
          available: availability === "available" ? true : undefined,
          limit: PAGE_SIZE,
          offset,
        },
        signal,
      ),
    [debounced, serverId, availability, offset],
  );

  return (
    <Card>
      <div className="flex flex-wrap gap-3 border-b border-slate-200 p-4">
        <Input
          className="max-w-xs"
          type="search"
          placeholder="Search name or description…"
          maxLength={200}
          value={search}
          onChange={(e) => {
            setSearch(e.target.value);
            setOffset(0);
          }}
        />
        <ServerFilter
          servers={servers}
          value={serverId}
          onChange={(v) => {
            setServerId(v);
            setOffset(0);
          }}
        />
        <select
          className={`${inputClass} max-w-44`}
          value={availability}
          onChange={(e) => {
            setAvailability(e.target.value as "available" | "all");
            setOffset(0);
          }}
        >
          <option value="available">Currently offered</option>
          <option value="all">Include removed</option>
        </select>
        <Button onClick={tools.reload}>Reload</Button>
      </div>
      {tools.error && (
        <div className="p-4">
          <ErrorBanner message={tools.error} onRetry={tools.reload} />
        </div>
      )}
      {!tools.data && tools.loading && <Spinner />}
      {tools.data && tools.data.items.length === 0 && (
        <Empty>No tools match. Tools appear here once a server is connected and discovered.</Empty>
      )}
      {tools.data && tools.data.items.length > 0 && (
        <table className="w-full">
          <thead>
            <tr>
              <th className={thClass}>Tool</th>
              <th className={thClass}>Server</th>
              <th className={thClass}>State</th>
              <th className={thClass}>Your access</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {tools.data.items.map((tool) => (
              <tr key={tool.id} className="cursor-pointer hover:bg-slate-50" onClick={() => setSelected(tool)}>
                <td className={tdClass}>
                  <div className="font-medium text-slate-900">{tool.name}</div>
                  <div className="line-clamp-2 max-w-xl text-xs text-slate-500">{tool.description}</div>
                </td>
                <td className={tdClass}>{tool.server_name}</td>
                <td className={tdClass}>
                  <div className="flex flex-wrap gap-1">
                    <Badge tone={tool.enabled ? "green" : "slate"}>{tool.enabled ? "enabled" : "disabled"}</Badge>
                    {tool.requires_approval && <Badge tone="amber">approval</Badge>}
                    {!tool.is_available && <Badge tone="red">removed</Badge>}
                  </div>
                </td>
                <td className={tdClass}>
                  <span title={tool.access_reason}>
                    <Badge tone={tool.can_execute ? "green" : "slate"}>
                      {tool.can_execute ? "can execute" : "no access"}
                    </Badge>
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {tools.data && (
        <Pagination total={tools.data.total} limit={PAGE_SIZE} offset={offset} onChange={setOffset} />
      )}
      {selected && (
        <ToolDrawer
          tool={selected}
          onClose={() => setSelected(null)}
          onUpdated={(tool) => {
            setSelected(tool);
            tools.reload();
          }}
        />
      )}
    </Card>
  );
}

function ResourceRow({ resource, canRead }: { resource: Resource; canRead: boolean }) {
  const [uri, setUri] = useState(resource.is_template ? resource.uri : "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [contents, setContents] = useState<JsonObject[] | null>(null);

  async function read() {
    setBusy(true);
    setError(null);
    try {
      const result = await api.readResource(resource.id, resource.is_template ? uri : undefined);
      setContents(result.contents);
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <li className="space-y-2 p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2 text-sm font-medium text-slate-900">
            {resource.name}
            <Badge tone="blue">{resource.server_name}</Badge>
            {resource.is_template && <Badge>template</Badge>}
            {resource.mime_type && <Badge>{resource.mime_type}</Badge>}
            {!resource.is_available && <Badge tone="red">removed</Badge>}
          </div>
          <div className="mt-1 break-all font-mono text-xs text-slate-500">{resource.uri}</div>
          {resource.description && <p className="mt-1 text-sm text-slate-600">{resource.description}</p>}
        </div>
        {canRead && (
          <div className="flex items-center gap-2">
            {resource.is_template && (
              <Input
                className="w-72 font-mono"
                aria-label="Concrete URI"
                value={uri}
                onChange={(e) => setUri(e.target.value)}
              />
            )}
            <Button small disabled={busy} onClick={() => void read()}>
              {busy ? "Reading…" : "Read"}
            </Button>
          </div>
        )}
      </div>
      {error && <ErrorBanner message={error} />}
      {contents &&
        contents.map((item, index) =>
          typeof item.text === "string" ? (
            <JsonBlock key={index} value={item.text} />
          ) : (
            <JsonBlock key={index} value={item} />
          ),
        )}
    </li>
  );
}

function PromptRow({ prompt, canGet }: { prompt: Prompt; canGet: boolean }) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<JsonObject[] | null>(null);

  async function fetchPrompt() {
    setBusy(true);
    setError(null);
    try {
      const args = Object.fromEntries(Object.entries(values).filter(([, v]) => v !== ""));
      setResult((await api.getPrompt(prompt.id, args)).messages);
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <li className="space-y-2 p-4">
      <div className="flex flex-wrap items-center gap-2 text-sm font-medium text-slate-900">
        {prompt.name}
        <Badge tone="blue">{prompt.server_name}</Badge>
        {!prompt.is_available && <Badge tone="red">removed</Badge>}
      </div>
      {prompt.description && <p className="text-sm text-slate-600">{prompt.description}</p>}
      {canGet && (
        <div className="flex flex-wrap items-end gap-3">
          {prompt.arguments.map((argument) => (
            <div key={argument.name} className="w-56">
              <Field label={`${argument.name}${argument.required ? " *" : ""}`} hint={argument.description}>
                <Input
                  value={values[argument.name] ?? ""}
                  onChange={(e) => setValues((c) => ({ ...c, [argument.name]: e.target.value }))}
                />
              </Field>
            </div>
          ))}
          <Button small disabled={busy} onClick={() => void fetchPrompt()}>
            {busy ? "Loading…" : "Get prompt"}
          </Button>
        </div>
      )}
      {error && <ErrorBanner message={error} />}
      {result && <JsonBlock value={result} />}
    </li>
  );
}

function ListTab<T extends { id: string }>({
  servers,
  load,
  empty,
  render,
}: {
  servers: McpServer[];
  load: (serverId?: string) => Promise<T[]>;
  empty: string;
  render: (item: T) => ReactNode;
}) {
  const [serverId, setServerId] = useState("");
  const items = useQuery(() => load(serverId || undefined), [serverId]);
  return (
    <Card>
      <div className="flex gap-3 border-b border-slate-200 p-4">
        <ServerFilter servers={servers} value={serverId} onChange={setServerId} />
        <Button onClick={items.reload}>Reload</Button>
      </div>
      {items.error && (
        <div className="p-4">
          <ErrorBanner message={items.error} onRetry={items.reload} />
        </div>
      )}
      {!items.data && items.loading && <Spinner />}
      {items.data && items.data.length === 0 && <Empty>{empty}</Empty>}
      {items.data && items.data.length > 0 && (
        <ul className="divide-y divide-slate-100">{items.data.map((item) => render(item))}</ul>
      )}
    </Card>
  );
}

type Tab = "tools" | "resources" | "prompts";

export default function ToolsPage() {
  const { can } = useAuth();
  const [tab, setTab] = useState<Tab>("tools");
  const servers = useQuery(
    (signal) => (can("servers:read") ? api.servers(signal) : Promise.resolve([])),
    [],
  );
  const serverList = servers.data ?? [];
  const canExecute = can("tools:execute");

  return (
    <>
      <PageHeader
        title="Tool Explorer"
        subtitle="Capabilities discovered from connected MCP servers"
      />
      <div className="mb-4 flex gap-1 border-b border-slate-200">
        {(["tools", "resources", "prompts"] as Tab[]).map((t) => (
          <button
            key={t}
            type="button"
            onClick={() => setTab(t)}
            className={`-mb-px border-b-2 px-4 py-2 text-sm font-medium capitalize ${
              tab === t
                ? "border-indigo-600 text-indigo-700"
                : "border-transparent text-slate-500 hover:text-slate-700"
            }`}
          >
            {t}
          </button>
        ))}
      </div>
      {tab === "tools" && <ToolsTab servers={serverList} />}
      {tab === "resources" && (
        <ListTab<Resource>
          servers={serverList}
          load={(id) => api.resources(id)}
          empty="No resources discovered."
          render={(r) => <ResourceRow key={r.id} resource={r} canRead={canExecute} />}
        />
      )}
      {tab === "prompts" && (
        <ListTab<Prompt>
          servers={serverList}
          load={(id) => api.prompts(id)}
          empty="No prompts discovered."
          render={(p) => <PromptRow key={p.id} prompt={p} canGet={canExecute} />}
        />
      )}
    </>
  );
}
