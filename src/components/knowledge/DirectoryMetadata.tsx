import { Link } from "@tanstack/react-router";
import { useEntities } from "@/hooks/use-knowledge";
import { directoryOf, DIRECTORY_RELATIONS } from "@/domain/taxonomy";
import type { Entity } from "@/domain/types";
import { useApp } from "@/lib/app-state";

export function DirectoryMetadata({ entity }: { entity: Entity }) {
  const { lang, t } = useApp();
  const { data = [] } = useEntities();
  const { group, option, uses } = directoryOf(entity);
  const links = data.flatMap((source) =>
    (source.directory?.relations ?? []).flatMap((link) => {
      const outgoing = source.id === entity.id;
      if (!outgoing && link.targetId !== entity.id) return [];
      const other = outgoing ? data.find((e) => e.id === link.targetId) : source;
      const kind = DIRECTORY_RELATIONS.find((k) => k.id === link.kind);
      if (!kind || !other) return [];
      return [{ other, label: (outgoing ? kind : kind.inverse)[lang], link }];
    }),
  );
  return (
    <div className="my-4 grid min-w-0 gap-2 text-sm leading-6 text-muted-foreground [overflow-wrap:anywhere]">
      <p>
        {[group?.[lang] ?? t("待分类", "Unclassified"), option?.[lang], ...uses.map((u) => u[lang])]
          .filter(Boolean)
          .join(" · ")}
      </p>
      {!!entity.aliases?.length && (
        <p>
          {t("别名与曾用名", "Aliases and former names")} · {entity.aliases.join(" / ")}
        </p>
      )}
      {links.map(({ other, label, link }) => (
        <p key={label + other.id}>
          {label} ·{" "}
          {other.type === "model" ? (
            <Link className="text-signal" to="/knowledge/model/$slug" params={{ slug: other.slug }}>
              {other.name[lang]}
            </Link>
          ) : (
            <Link
              className="text-signal"
              to="/knowledge/$type/$slug"
              params={{ type: other.type, slug: other.slug }}
            >
              {other.name[lang]}
            </Link>
          )}{" "}
          {[link.validFrom, link.validUntil].filter(Boolean).join(" – ")}{" "}
          <a className="underline" href={link.evidenceRef} target="_blank" rel="noreferrer">
            {t("依据", "Source")}
          </a>
        </p>
      ))}
    </div>
  );
}
