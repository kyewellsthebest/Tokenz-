import type { Request, Response } from "express";
import {
  Injectable,
  Logger,
} from "@nestjs/common";

export interface User {
  id: number;
  name: string;
  tags?: string[];
}

export type Handler<T = unknown> = (req: Request, res: Response) => Promise<T>;

type Pair = {
  a: number;
  b: number;
};

export enum Role {
  Admin = "admin",
  Guest = "guest",
}

export abstract class Repo<T extends { id: number }> implements Iterable<T> {
  private readonly items = new Map<number, T>();

  constructor(private readonly logger: Logger) {}

  public async find(id: number): Promise<T | undefined> {
    return this.items.get(id);
  }

  protected abstract validate(item: T): boolean;

  static create<U extends { id: number }>(logger: Logger): Repo<U> {
    throw new Error(`not implemented: ${logger}`);
  }

  *[Symbol.iterator](): Iterator<T> {
    yield* this.items.values();
  }
}

export function isUser(value: unknown): value is User {
  return typeof value === "object" && value !== null && "id" in value;
}

export const toUser = async (raw: Record<string, unknown>): Promise<User> => {
  return { id: Number(raw.id), name: String(raw.name) };
};

declare function legacy(x: number): void;
