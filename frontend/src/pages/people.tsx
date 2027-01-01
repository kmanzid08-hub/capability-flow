import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUpRight, LayoutGrid, List, MapPin, Plus, RefreshCw, Search } from "lucide-react";
import { useDeferredValue, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { StatusBadge } from "../components/StatusBadge";
import { PageHeader } from "../components/ui";
import { Avatar } from "../components/ui/Avatar";
import { EmptyState } from "../components/ui/EmptyState";
import { Pagination } from "../components/ui/Pagination";
import { Skeleton } from "../components/ui/Skeleton";
import { api } from "../lib/api";
import { directoryOptions, filterPeople } from "../lib/people";
import { qk } from "../lib/queryKeys";
import { useWorkspace } from "../lib/workspace";
import type { Person } from "../types";
export function PeoplePage() {
  const [params, setParams] = useSearchParams();
  const education = params.get("education") ?? "";
  const experience = params.get("experience") ?? "";
  const kind = params.get("kind") === "consulting" ? "consulting" : "all";
  const minimum = params.get("minimum") ?? "";
  const evidence = Boolean(education.trim() || experience.trim() || minimum || kind === "consulting");
  const query = useQuery(directoryOptions(education, experience, kind, minimum)); const queryClient = useQueryClient();
  const { canWrite, role } = useWorkspace(); const searchInput = useRef<HTMLInputElement>(null);
  const [duplicates, setDuplicates] = useState<Record<string, number> | null>(null);
  const [cleanupMessage, setCleanupMessage] = useState("");
  const [cleaning, setCleaning] = useState(false);
  const search = params.get("q") ?? ""; const term = useDeferredValue(search);
  const availability = params.get("availability") ?? ""; const country = params.get("country") ?? "";
  const sort = params.get("sort") ?? "name"; const view = params.get("view") ?? "list";
  const pageSize = params.get("size") === "50" ? 50 : 25;
  const requestedPage = Math.max(1, Math.floor(Number(params.get("page"))) || 1);
  const update = (key: string, value: string, reset = true) => setParams((current) => { const next = new URLSearchParams(current); if (value) next.set(key, value); else next.delete(key); if (reset) next.delete("page"); return next; }, { replace: true });
  const countries = useMemo(() => [...new Set((query.data ?? []).map((p) => p.country_of_residence).filter((v): v is string => Boolean(v)))].sort(), [query.data]);
  const filtered = useMemo(() => filterPeople(query.data ?? [], term, availability, country).sort((a, b) => sort === "updated" ? Date.parse(b.updated_at) - Date.parse(a.updated_at) : a.display_name.localeCompare(b.display_name)), [query.data, term, availability, country, sort]);
  const page = Math.min(requestedPage, Math.max(1, Math.ceil(filtered.length / pageSize)));
  const visible = filtered.slice((page - 1) * pageSize, page * pageSize);
  const prefetch = (id: string) => { void queryClient.prefetchQuery({ queryKey: qk("person", id), queryFn: ({ signal }) => api<Person>(`/people/${id}`, { signal }), staleTime: 60_000 }); };
  const checkDuplicates = async (apply = false) => {
    setCleaning(true); setCleanupMessage("");
    try {
      const result = await api<Record<string, number>>("/people/duplicates", { method: apply ? "POST" : "GET", timeoutMs: 120000 });
      const count = Object.values(result).reduce((a, b) => a + b, 0);
      setDuplicates(apply ? null : result);
      setCleanupMessage(apply ? `Merged ${count} exact duplicate records. Source documents preserved.` : `${count} exact duplicate records found.`);
      if (apply) await queryClient.invalidateQueries();
    } catch (err) { setCleanupMessage(err instanceof Error ? err.message : "Cleanup failed"); }
    finally { setCleaning(false); }
  };
  return <div className="cf-page"><PageHeader eyebrow="Your talent directory" title="People" action={canWrite && <Link to="/people/new" className="cf-button cf-button-primary"><Plus size={15} />Add person</Link>}>The people and expertise behind your next project.</PageHeader>
    {["owner", "admin"].includes(role) && <div className="cf-panel mb-4">
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div><h2 className="font-medium">Duplicate records</h2><p className="text-xs text-slate-500">Check identical profile entries. All distinct records and documents are retained.</p></div>
        <button className="cf-button" disabled={cleaning} onClick={() => void checkDuplicates()}>Check duplicates</button>
      </div>
      {cleanupMessage && <p className="mt-2 text-sm" role="status">{cleanupMessage}</p>}
      {duplicates && <div className="mt-2 flex flex-wrap items-center gap-3">
        {Object.entries(duplicates).map(([name, count]) => <span className="text-xs text-slate-600" key={name}>{name}: {count}</span>)}
        {Object.values(duplicates).some(n => n > 0) && <button className="cf-button cf-button-primary" disabled={cleaning} onClick={() => void checkDuplicates(true)}>Merge exact duplicates</button>}
      </div>}
    </div>}
    <div className="cf-toolbar"><label className="cf-search"><Search size={17} /><input ref={searchInput} value={search} onChange={(e) => update("q", e.target.value)} placeholder="Search name, title, country, email..." aria-label="Search people" />{search && <button className="text-slate-400 px-1" aria-label="Clear search" onClick={() => update("q", "")}>x</button>}</label>
      <div className="flex flex-wrap items-center gap-2"><select className="cf-select" aria-label="Filter by availability" value={availability} onChange={(e) => update("availability", e.target.value)}><option value="">All availability</option><option value="available">Available</option><option value="partially_available">Partially available</option><option value="unavailable">Unavailable</option><option value="unknown">Not recorded</option></select><select className="cf-select" aria-label="Filter by country" value={country} onChange={(e) => update("country", e.target.value)}><option value="">All countries</option>{countries.map((value) => <option key={value}>{value}</option>)}</select><select className="cf-select" aria-label="Sort people" value={sort} onChange={(e) => update("sort", e.target.value)}><option value="name">Name A-Z</option><option value="updated">Recently updated</option></select><div className="cf-view-toggle"><button aria-label="List view" aria-pressed={view === "list"} onClick={() => update("view", "list", false)}><List size={16} /></button><button aria-label="Grid view" aria-pressed={view === "grid"} onClick={() => update("view", "grid", false)}><LayoutGrid size={15} /></button></div><button className="cf-icon-button" aria-label="Refresh people" onClick={() => void query.refetch()} disabled={query.isFetching}><RefreshCw size={15} className={query.isFetching ? "animate-spin" : ""} /></button></div></div>
    <div className="mb-4">
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="text-sm font-medium">Degree or field of study
          <input className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 font-normal" maxLength={160} value={education} onChange={e => update("education", e.target.value)} placeholder="Water, sanitation, hydraulics" />
        </label>
        <label className="text-sm font-medium">Employment or projects
          <input className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 font-normal" maxLength={160} value={experience} onChange={e => update("experience", e.target.value)} placeholder="TVET, university, higher education" />
        </label>
      </div>
      <div className="grid gap-3 sm:grid-cols-2 mt-3">
        <label className="text-sm font-medium">Experience type
          <select className="cf-select mt-1 w-full" value={kind} onChange={e => update("kind", e.target.value === "all" ? "" : e.target.value)}>
            <option value="all">All recorded experience</option>
            <option value="consulting">Explicit consulting roles only</option>
          </select>
        </label>
        <label className="text-sm font-medium">Minimum relevant years
          <select className="cf-select mt-1 w-full" value={minimum} onChange={e => update("minimum", e.target.value)}>
            <option value="">Any duration</option>
            {Array.from({length: 30}, (_, i) => i + 1).map(n => <option key={n} value={n}>{n} {n === 1 ? "year" : "years"}</option>)}
          </select>
        </label>
      </div>
      <p className="mt-2 text-xs text-slate-500">Separate alternatives with commas (up to 8 per field). People must match both fields when both are filled. Duration counts only matching recorded assignments, merges overlaps, and uses conservative dates (365 days per year). Missing dates contribute zero. Review the actual duties and proof before declaring compliance.</p>
    </div>
    <div className="flex justify-between mb-3"><p className="text-xs text-slate-400" aria-live="polite">{query.isError ? "Search unavailable" : query.isPending ? "Loading your directory..." : `${filtered.length} ${filtered.length === 1 ? "person" : "people"}${search || availability || country ? ` of ${query.data?.length ?? 0}` : evidence ? " matching your filters" : " in your workspace"}`}</p>{(evidence || search || availability || country) && <button className="text-xs text-slate-500 hover:text-ink" onClick={() => setParams({ view, sort })}>Clear filters</button>}</div>
    {query.error && <p role="alert" className="cf-alert cf-alert-error mb-4">{query.error.message} <button className="underline" onClick={() => void query.refetch()}>Retry</button></p>}
    {query.isError ? null : query.isPending ? <div className="cf-table-wrap"><Skeleton rows={7} title="Loading people" /></div> : !visible.length ? <div className="cf-panel"><EmptyState title={evidence || query.data?.length ? "No matching people" : "Build your talent directory"} description={evidence || query.data?.length ? "Try different keywords or clear the filters." : "Add a person, then upload their CV and supporting evidence."} action={canWrite && !evidence && !query.data?.length && <Link className="cf-button cf-button-primary" to="/people/new">Add your first person</Link>} /></div> : <>
      {view === "grid" ? <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">{visible.map((person) => <Link key={person.id} to={`/people/${person.id}`} onMouseEnter={() => prefetch(person.id)} onFocus={() => prefetch(person.id)} className="cf-panel group hover:border-slate-300"><div className="flex items-start justify-between"><Avatar name={person.display_name} /><ArrowUpRight size={16} className="text-slate-300 group-hover:text-ink" /></div><h2 className="font-semibold mt-5 text-[15px]">{person.display_name}</h2><p className="text-xs text-slate-500 mt-1 min-h-8">{person.professional_title || "Title not recorded"}{person.matched_experience_days !== undefined && <span className="block text-slate-600">{(Math.floor(person.matched_experience_days / 36.5) / 10).toFixed(1)} recorded years (matching)</span>}</p><div className="flex items-center justify-between gap-3 mt-5"><span className="text-[11px] text-slate-400 flex items-center gap-1.5"><MapPin size={12} />{person.country_of_residence || "Not recorded"}</span><StatusBadge value={person.availability_status} /></div></Link>)}</div> : <div className="cf-table-wrap"><div className="overflow-x-auto"><table className="cf-table"><thead><tr><th>Person</th><th className="hidden md:table-cell">Location</th><th>Availability</th><th className="hidden lg:table-cell">Profile</th><th><span className="sr-only">Open profile</span></th></tr></thead><tbody>{visible.map((person) => <tr key={person.id} onMouseEnter={() => prefetch(person.id)}><td><div className="flex items-center gap-3"><Avatar name={person.display_name} /><div className="min-w-0"><Link className="font-medium hover:underline text-[13px]" to={`/people/${person.id}`} onFocus={() => prefetch(person.id)}>{person.display_name}</Link><p className="mt-1 text-xs text-slate-400 max-w-xs truncate">{person.professional_title || "Title not recorded"}{person.matched_experience_days !== undefined && <span className="block text-slate-600">{(Math.floor(person.matched_experience_days / 36.5) / 10).toFixed(1)} recorded years (matching)</span>}</p></div></div></td><td className="hidden md:table-cell text-slate-500">{person.country_of_residence || "\u2014"}</td><td><StatusBadge value={person.availability_status} /></td><td className="hidden lg:table-cell"><StatusBadge value={person.profile_status} /></td><td><Link to={`/people/${person.id}`} className="cf-icon-button" aria-label={`Open ${person.display_name}`}><ArrowUpRight size={15} /></Link></td></tr>)}</tbody></table></div></div>}
      <Pagination page={page} total={filtered.length} pageSize={pageSize} onChange={(n) => update("page", String(n), false)} onSizeChange={(n) => update("size", String(n))} />
    </>}
    {!query.isPending && !query.error && <p className="mt-5 text-[11px] text-slate-400">The top search box covers names, titles, locations and email addresses across the loaded workspace directory.</p>}
  </div>;
}
