import { describe, it, expect } from "vitest";
import React from "react";
import { render, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import NotFound from "../NotFound.jsx";
describe("rickshaw 404 game", () => {
  it("shows game, start enables pick up, home link stays", () => {
    const { getByTestId, getByText } = render(<MemoryRouter initialEntries={["/lost"]}><NotFound /></MemoryRouter>);
    expect(getByTestId("rickshaw-404-game")).toBeTruthy();
    fireEvent.click(getByText("Start game"));
    expect(getByText("Pick up").disabled).toBe(false);
    expect(getByTestId("not-found-home-link")).toBeTruthy();
  });
});
