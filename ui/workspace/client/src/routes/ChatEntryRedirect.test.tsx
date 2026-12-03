import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import ChatEntryRedirect from './ChatEntryRedirect';

function Destination() {
  const { pathname, search, hash } = useLocation();
  return <div>{pathname + search + hash}</div>;
}

describe('ChatEntryRedirect', () => {
  it.each(['/', '/c'])('preserves query and fragment from %s', (entry) => {
    const suffix = '?prompt=hello%20world&model=test&projectId=abc#section';
    render(
      <MemoryRouter initialEntries={[entry + suffix]}>
        <Routes>
          <Route path="/" element={<ChatEntryRedirect />} />
          <Route path="/c" element={<ChatEntryRedirect />} />
          <Route path="/c/new" element={<Destination />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByText('/c/new' + suffix)).toBeInTheDocument();
  });
});
