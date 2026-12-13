export type CatalogErrorCode = "notification-gap" | "refresh-pending" |
  "refresh-failed" | "stale-catalog";

export class CatalogError extends Error {
  readonly code: CatalogErrorCode;

  constructor(code: CatalogErrorCode, message: string) {
    super(message);
    this.name = "CatalogError";
    this.code = code;
  }
}

export interface CatalogAccess {
  assertCurrent(): void;
}

export interface RefreshTicket {
  readonly epoch: symbol;
  readonly revision: number;
}

type State =
  | { kind: "notification-gap" | "refresh-failed" }
  | { kind: "refresh-pending" | "ready"; ticket: RefreshTicket };

/** One ordering fence per authoritative catalog scope, not a registry.
 * The caller owns the actual listing and must observe connection/notification
 * events at ingress. Call begin before enumerating; publish only a complete
 * listing with continuous observation (restored first after a gap).
 * Pi 1.10.0's built-in MCP can publish an older tools/list completion after
 * a newer one on the same connection (see test/core/pi-host.test.js).
 * Public registration events do not expose those refreshes; this fence
 * orders only the lifecycle and refresh events its caller can observe. */
export class CatalogRefresh {
  #epoch = Symbol();
  #revision = 0;
  #state: State = { kind: "notification-gap" };

  replaceConnection(): symbol {
    this.#epoch = Symbol();
    this.#revision = 0;
    this.#state = { kind: "notification-gap" };
    return this.#epoch;
  }

  begin(epoch: symbol): RefreshTicket | undefined {
    if (epoch !== this.#epoch) return undefined;
    const ticket = Object.freeze({ epoch, revision: ++this.#revision });
    this.#state = { kind: "refresh-pending", ticket };
    return ticket;
  }

  notificationGap(epoch: symbol): void {
    if (epoch === this.#epoch) this.#state = { kind: "notification-gap" };
  }

  fail(ticket: RefreshTicket): void {
    if (this.#state.kind === "refresh-pending" && this.#state.ticket === ticket) {
      this.#state = { kind: "refresh-failed" };
    }
  }

  publish(ticket: RefreshTicket): CatalogAccess | undefined {
    if (this.#state.kind !== "refresh-pending" || this.#state.ticket !== ticket) return undefined;
    this.#state = { kind: "ready", ticket };
    return Object.freeze({
      assertCurrent: () => {
        const state = this.#state;
        if (ticket.epoch !== this.#epoch || (state.kind === "ready" && state.ticket !== ticket)) {
          throw new CatalogError("stale-catalog", "Catalog changed; rediscover the tool.");
        }
        if (state.kind !== "ready") {
          throw new CatalogError(state.kind, state.kind === "notification-gap"
            ? "Tela MCP session or notification stream lost. Reload Pi for a fresh handshake and listing."
            : "Catalog is unavailable until an ordered full refresh settles.");
        }
      },
    });
  }
}
