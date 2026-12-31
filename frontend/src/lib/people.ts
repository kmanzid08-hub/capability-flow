import { queryOptions } from "@tanstack/react-query";
import type { PeoplePage, Person } from "../types";
import { api } from "./api";
import { qk } from "./queryKeys";

/** Apply evidence filters on the server. Read all pages before filtering.
 * Cached only in memory, once per workspace. Never silently stop at 50/100 records.
 */
export async function fetchDirectory(signal?: AbortSignal, filters = ""): Promise<Person[]> {
  const records = new Map<string, Person>();
  let offset = 0;
  while (true) {
    const page = await api<PeoplePage>(`/people${filters ? "/search/experience" : ""}?limit=100&offset=${offset}${filters}`, { signal });
    for (const person of page.items) records.set(person.id, { ...person, matched_experience_days: page.experience_days?.[person.id] });
    offset += page.items.length;
    if (offset >= page.total) break;
    if (page.items.length === 0) throw new Error("The directory changed while loading. Please refresh to load the remaining records.");
  }
  return [...records.values()];
}
export function directoryOptions(education = "", experience = "", kind = "all", minimum = "") {
  const params = new URLSearchParams();
  if (education.trim()) params.set("education", education.trim());
  if (experience.trim()) params.set("experience", experience.trim());
  if (kind === "consulting") params.set("experience_kind", kind);
  if (minimum) params.set("minimum_years", minimum);
  const filters = params.size ? "&" + params.toString() : "";
  return queryOptions({ queryKey: filters ? qk("people", "directory", filters) : qk("people", "directory"), queryFn: ({ signal }) => fetchDirectory(signal, filters), staleTime: 60_000 });
}
export function filterPeople(people: Person[], search: string, availability: string, country: string) {
  const term = search.trim().toLocaleLowerCase();
  return people.filter((person) =>
    (!availability || person.availability_status === availability) &&
    (!country || person.country_of_residence === country) &&
    (!term || [person.display_name, person.professional_title, person.country_of_residence, person.primary_email].some((value) => value?.toLocaleLowerCase().includes(term))),
  );
}
